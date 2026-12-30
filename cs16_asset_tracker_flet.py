"""Interfaz de CS 1.6 Asset & Server Tracker (Flet)."""

import asyncio
import contextlib
import json
import sqlite3
import subprocess
import sys
import threading
import webbrowser
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import flet as ft

import cs16_core as core
import cs16_data as data
from cs16_texts import translate

# Verde oliva y dorado de los menús originales de CS 1.6.
FIELD = "#2C3327"
BASE = "#3E4637"
PANEL = "#4C5844"
RAISED = "#5A6851"
LIGHT = "#889180"
DARK = "#282E22"
TEXT = "#E4E9DF"
MUTED = "#BDC6B3"
GOLD = "#D9C65B"
RUST = "#F0A077"

POLL_SECONDS = 2.0
QUERY_EVERY = 5  # Cada cuántas revisiones se insiste con un servidor que no contesta.
PAGE_ROWS = 200
LIVE_ROWS = 60

ICONS = {
    "model": ft.Icons.ACCESSIBILITY_NEW, "map": ft.Icons.MAP, "sound": ft.Icons.VOLUME_UP,
    "sprite": ft.Icons.AUTO_AWESOME, "gfx": ft.Icons.IMAGE, "wad": ft.Icons.TEXTURE,
    "script_txt": ft.Icons.DESCRIPTION, "resource_list": ft.Icons.LIST_ALT,
    "sensitive": ft.Icons.WARNING_AMBER, "other": ft.Icons.INSERT_DRIVE_FILE,
}
CATEGORIES = list(ICONS)


# --------------------------------------------------------------------------- piezas visuales


# Borde con relieve, al estilo de los menús de CS 1.6.
def bevel(raised: bool = True) -> ft.Border:
    top, bottom = (LIGHT, DARK) if raised else (DARK, LIGHT)
    return ft.Border(
        left=ft.BorderSide(1, top), top=ft.BorderSide(1, top),
        right=ft.BorderSide(1, bottom), bottom=ft.BorderSide(1, bottom),
    )


# Recuadro con borde que agrupa controles.
def panel(content: ft.Control, *, raised: bool = True, padding: float = 16, **extra: Any) -> ft.Container:
    return ft.Container(
        content=content, padding=padding, bgcolor=PANEL if raised else FIELD, border=bevel(raised), **extra
    )


# Texto con el estilo del programa.
def label(text: str, *, size: float = 13, color: str = TEXT, bold: bool = False, **extra: Any) -> ft.Text:
    return ft.Text(text, size=size, color=color, weight=ft.FontWeight.BOLD if bold else None, **extra)


# Botón con el estilo del programa.
def button(
    text: str, on_click: Any, *, icon: Any = None, primary: bool = False, disabled: bool = False,
    tooltip: str | None = None,
) -> ft.Button:
    states = ft.ControlState
    return ft.Button(
        content=text, icon=icon, on_click=on_click, disabled=disabled, tooltip=tooltip,
        style=ft.ButtonStyle(
            shape=ft.RoundedRectangleBorder(radius=1),
            padding=ft.Padding.symmetric(horizontal=16, vertical=14 if primary else 12),
            elevation=0,
            bgcolor={
                states.DISABLED: BASE, states.HOVERED: "#E8D77A" if primary else "#677660",
                states.DEFAULT: GOLD if primary else RAISED,
            },
            color={states.DISABLED: "#8D9784", states.DEFAULT: DARK if primary else TEXT},
            icon_color={states.DISABLED: "#8D9784", states.DEFAULT: DARK if primary else GOLD},
            side={
                states.FOCUSED: ft.BorderSide(2, TEXT), states.DISABLED: ft.BorderSide(1, PANEL),
                states.DEFAULT: ft.BorderSide(1, LIGHT),
            },
            text_style=ft.TextStyle(size=13, weight=ft.FontWeight.BOLD),
        ),
    )


# Campo de texto con el estilo del programa.
def text_field(caption: str, **extra: Any) -> ft.TextField:
    return ft.TextField(
        label=caption, filled=True, fill_color=FIELD,
        border={
            ft.ControlState.FOCUSED: ft.UnderlineInputBorder(ft.BorderSide(2, GOLD), border_radius=1),
            ft.ControlState.DEFAULT: ft.UnderlineInputBorder(ft.BorderSide(1, LIGHT), border_radius=1),
        },
        label_style=ft.TextStyle(color=MUTED), color=TEXT, cursor_color=GOLD,
        text_size=14, content_padding=ft.Padding.symmetric(horizontal=12, vertical=8), helper_style=ft.TextStyle(color=MUTED, size=12), helper_max_lines=2,
        error_style=ft.TextStyle(color=RUST, size=12), **extra,
    )


# La ventana completa: guarda el estado y arma cada pantalla.
class App:
    # Carga ajustes y base de datos, y deja el estado inicial de cada pantalla.
    def __init__(self, page: ft.Page) -> None:
        self.page = page
        self.folder = data.data_dir()
        self.db = data.TrackerDB(self.folder / "cs16_descargas.db")
        self.settings_path = self.folder / "cs16_ajustes.json"
        try:
            loaded = json.loads(self.settings_path.read_text(encoding="utf-8"))
            self.settings: dict[str, Any] = loaded if isinstance(loaded, dict) else {}
        except (OSError, ValueError):
            self.settings = {}
        saved = self.settings.get("game_dir")
        self.game: core.Game | None = core.resolve_game(Path(saved)) if saved else None
        self.view = "detect"
        self.busy = False

        self.picker = ft.FilePicker()
        page.services.append(self.picker)
        self.sidebar = ft.Container(width=195, bgcolor=PANEL, border=bevel())
        self.body = ft.Container(expand=True, padding=ft.Padding.only(left=20, right=20, top=18, bottom=14))
        self.progress_text = label("", color=MUTED)
        self.progress_bar = ft.ProgressBar(color=GOLD, bgcolor=FIELD, bar_height=6, expand=True)
        self.progress_row = ft.Container(
            ft.Row([self.progress_text, self.progress_bar], spacing=14), visible=False,
            padding=ft.Padding.symmetric(horizontal=20, vertical=10), bgcolor=PANEL, border=bevel(),
        )

        # Detectar
        self.phase = "idle"  # idle, preparing, running, finishing, done
        self.stop = threading.Event()
        self.idle = asyncio.Event()
        self.idle.set()
        self.server_name = ""
        self.resolved = ""
        self.typed = ""  # La dirección tal como se escribió, antes de resolverla.
        self.live: list[core.Item] = []
        self.present_count = 0
        self.session_ids: dict[tuple[str, str], int] = {}
        self.offline_note = ""
        self.address = text_field("", on_submit=self.on_check, on_change=self.on_address_change, width=300)
        self.map_field = text_field("", width=300)
        self.check_note = label("", color=MUTED)

        # Biblioteca
        self.selection: tuple[str, Any] | None = None
        self.category = "all"
        self.sort = ("rel_path", False)
        self.limit = PAGE_ROWS
        self.search = text_field("", prefix_icon=ft.Icons.SEARCH, on_change=self.on_search, expand=True)
        self.search_token = 0
        self.table = ft.Container(expand=True)
        self.chips = ft.Row(wrap=True, spacing=4, run_spacing=4)

        # Limpiar
        self.clean_source = "servers"
        self.clean_checked: set[str] = set()
        self.clean_copy: core.Game | None = None
        self.clean_found: data.Selection | None = None
        self.clean_skip: set[data.PackFile] = set()
        self.clean_shared = 0

    # ----------------------------------------------------------------- utilidades

    @property
    def lang(self) -> str:
        return "en" if self.settings.get("language") == "en" else "es"

    @property
    def auto_server(self) -> bool:
        """Si la consola puede cambiar el servidor de la detección. Activado de fábrica."""
        return bool(self.settings.get("auto_server", True))

    @property
    def backups(self) -> Path:
        return Path(self.settings.get("backup_dir") or self.folder / "respaldos")

    def t(self, key: str, **values: object) -> str:
        return translate(self.lang, key, **values)

    # Bytes a KB, MB o GB, con coma decimal en español.
    def size(self, value: float) -> str:
        for unit in ("B", "KB", "MB", "GB"):
            if value < 1024 or unit == "GB":
                break
            value /= 1024
        text = f"{value:.0f}" if unit == "B" or value >= 100 else f"{value:.1f}"
        return f"{text if self.lang == 'en' else text.replace('.', ',')} {unit}"

    def files_size(self, count: int, size: float) -> str:
        return self.t("file_size" if count == 1 else "files_size", count=count, size=self.size(size))

    def server_label(self, address: str, name: str = "") -> str:
        return name or (self.t("unknown_server") if address == data.UNKNOWN else address)

    def map_label(self, name: str) -> str:
        return self.t("unknown_map") if name == data.UNKNOWN else name

    # Guarda los ajustes en cs16_ajustes.json.
    def save_settings(self, **values: Any) -> None:
        self.settings.update(values)
        try:
            self.settings_path.write_text(
                json.dumps(self.settings, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except OSError as exc:
            self.message(self.t("error"), [str(exc)])

    async def work(self, text: str, func: Callable[[core.Progress], Any]) -> Any:
        """Corre una tarea larga fuera de la interfaz y muestra el avance abajo."""
        state = [0, 0]

        def progress(done: int, total: int) -> None:
            state[:] = done, total

        self.busy = True
        self.progress_text.value = text
        self.progress_row.visible = True
        task = asyncio.create_task(asyncio.to_thread(func, progress))
        try:
            while not task.done():
                self.progress_bar.value = min(state[0] / state[1], 1) if state[1] else None
                self.page.update()
                await asyncio.wait({task}, timeout=0.2)
            return task.result()
        finally:
            self.busy = False
            self.progress_row.visible = False
            self.page.update()

    def message(self, title: str, lines: list[str], *actions: ft.Control) -> None:
        self.dialog(title, ft.Column([label(x, selectable=True) for x in lines], tight=True, spacing=8), [
            *actions, button(self.t("accept"), lambda: self.page.pop_dialog(), primary=not actions),
        ])

    def dialog(self, title: str, content: ft.Control, actions: list[ft.Control]) -> None:
        self.page.show_dialog(ft.AlertDialog(
            modal=True, title=label(title, size=18, bold=True, color=GOLD), bgcolor=PANEL,
            content=ft.Container(content, width=520), actions=actions, scrollable=True,
            shape=ft.RoundedRectangleBorder(radius=1, side=ft.BorderSide(1, LIGHT)),
        ))

    def fail(self, exc: Exception) -> None:
        text = self.t(exc.key, detail=exc.detail) if isinstance(exc, data.BackupError) else str(exc)
        self.message(self.t("error"), [text])

    def reveal(self, target: Path) -> None:
        """Muestra un archivo o una carpeta en el explorador."""
        try:
            if sys.platform == "win32":
                args = ["explorer", str(target)] if target.is_dir() else ["explorer", "/select,", str(target)]
            elif sys.platform == "darwin":
                args = ["open", str(target)] if target.is_dir() else ["open", "-R", str(target)]
            else:
                args = ["xdg-open", str(target if target.is_dir() else target.parent)]
            subprocess.Popen(args)
        except OSError as exc:
            self.fail(exc)

    # Recorta listas largas y agrega 'y N más'.
    def limited(self, names: list[str], maximum: int = 8) -> list[str]:
        extra = len(names) - maximum
        return names[:maximum] + ([self.t("and_more", count=extra)] if extra > 0 else [])

    # ----------------------------------------------------------------- estructura

    # Configura la ventana y dibuja la primera pantalla.
    def start_ui(self) -> None:
        page = self.page
        page.title = f"CS 1.6 Asset & Server Tracker v{core.VERSION}"
        page.theme_mode = ft.ThemeMode.DARK
        page.padding = 0
        page.bgcolor = BASE
        page.theme = page.dark_theme = ft.Theme(
            font_family="Tahoma",
            color_scheme=ft.ColorScheme(
                primary=GOLD, on_primary=DARK, surface=PANEL, on_surface=TEXT, on_surface_variant=MUTED,
                outline=LIGHT, secondary_container=RAISED, on_secondary_container=TEXT,
            ),
        )
        page.window.width, page.window.height = 1180, 760
        page.window.min_width, page.window.min_height = 1000, 640
        page.window.prevent_close = True
        page.window.on_event = self.on_window_event
        self.render()
        page.add(ft.Column([
            ft.Row([self.sidebar, self.body], expand=True, spacing=0,
                   vertical_alignment=ft.CrossAxisAlignment.STRETCH),
            self.progress_row,
        ], expand=True, spacing=0))
        if self.game is None:
            page.run_task(self.on_choose_game)

    async def on_window_event(self, event: ft.WindowEvent) -> None:
        if event.type != ft.WindowEventType.CLOSE:
            return
        if self.busy and self.phase != "preparing":
            self.message(self.t("busy_close"), [])
            return
        # Primero se guarda lo detectado y recién después se cierra.
        self.stop.set()
        await self.idle.wait()
        self.db.close()
        with contextlib.suppress(RuntimeError):  # La sesión termina junto con la ventana.
            await self.page.window.destroy()

    # Redibuja el menú lateral y la pantalla actual. Llamar después de cambiar el estado.
    def render(self) -> None:
        self.sidebar.content = self.build_sidebar()
        self.body.content = {
            "detect": self.build_detect, "library": self.build_library, "clean": self.build_clean,
            "backups": self.build_backups, "settings": self.build_settings,
        }[self.view]()
        self.page.update()

    def go(self, view: str) -> None:
        self.view = view
        self.render()

    # Menú lateral y datos del juego elegido.
    def build_sidebar(self) -> ft.Control:
        items: list[ft.Control] = [
            ft.Container(
                ft.Column([
                    label("CS 1.6", size=26, bold=True, color=GOLD),
                    label("Asset & Server Tracker", size=12, color=MUTED),
                    label(f"v{core.VERSION} · {core.AUTHOR}", size=11, color=MUTED),
                ], spacing=0), padding=ft.Padding.only(left=18, top=16, bottom=18),
            )
        ]
        for view, icon in (
            ("detect", ft.Icons.RADAR), ("library", ft.Icons.INVENTORY_2), ("clean", ft.Icons.CLEANING_SERVICES),
            ("backups", ft.Icons.ARCHIVE), ("settings", ft.Icons.TUNE),
        ):
            active = view == self.view
            items.append(ft.TextButton(
                content=ft.Row([
                    ft.Icon(icon, size=19, color=GOLD if active else MUTED),
                    label(self.t(f"nav_{view}"), size=14, bold=active, color=GOLD if active else TEXT),
                ], spacing=12),
                on_click=lambda _e, v=view: self.go(v),
                style=ft.ButtonStyle(
                    shape=ft.RoundedRectangleBorder(radius=0), bgcolor=BASE if active else None,
                    padding=ft.Padding.symmetric(horizontal=18, vertical=15),
                    side={ft.ControlState.FOCUSED: ft.BorderSide(2, TEXT)},
                ),
            ))
        game = self.game
        edition = self.t("game_none") if game is None else "Steam" if game.is_steam else "No Steam"
        items += [
            ft.Container(expand=True),
            ft.Container(
                ft.Column([
                    label(self.t("game"), size=12, color=MUTED),
                    label(edition, bold=True, size=14),
                    label(str(game.parent) if game else "", size=11, color=MUTED, max_lines=2,
                          overflow=ft.TextOverflow.ELLIPSIS, tooltip=str(game.mod_dir) if game else None),
                    button(self.t("change"), self.on_choose_game),
                ], spacing=6),
                padding=16, border=ft.Border(top=ft.BorderSide(1, LIGHT)),
            ),
        ]
        return ft.Column(items, spacing=0, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)

    def heading(self, text: str, help_text: str = "") -> ft.Control:
        parts: list[ft.Control] = [label(text, size=22, bold=True)]
        if help_text:
            parts.append(label(help_text, color=MUTED))
        return ft.Column(parts, spacing=4)

    # ----------------------------------------------------------------- elección del juego

    # Muestra las instalaciones encontradas para elegir una.
    async def on_choose_game(self) -> None:
        if self.busy or self.phase not in ("idle", "done"):
            self.message(self.t("game_locked"), [])
            return
        games = await asyncio.to_thread(core.find_games)
        rows: list[ft.Control] = [label(self.t("game_found" if games else "game_not_found"), color=MUTED)]
        for game in games:
            rows.append(ft.Row([
                ft.Column([
                    label("Steam" if game.is_steam else "No Steam", bold=True),
                    label(str(game.mod_dir), size=12, color=MUTED, selectable=True),
                ], spacing=2, expand=True),
                button(self.t("game_use"), lambda _e, g=game: self.set_game(g), primary=game == self.game),
            ]))
        actions: list[ft.Control] = [button(self.t("game_browse"), self.on_browse_game, icon=ft.Icons.FOLDER_OPEN)]
        if self.game:
            actions.append(button(self.t("cancel"), lambda: self.page.pop_dialog()))
        self.dialog(self.t("game_pick"), ft.Column(rows, tight=True, spacing=12), actions)

    async def on_browse_game(self) -> None:
        if self.busy or self.phase not in ("idle", "done"):
            self.message(self.t("game_locked"), [])
            return
        folder = await self.picker.get_directory_path(dialog_title=self.t("game_browse"))
        if not folder:
            return
        game = await asyncio.to_thread(core.resolve_game, Path(folder))
        if game:
            self.set_game(game)
        else:
            self.message(self.t("game"), [self.t("game_bad")])

    def set_game(self, game: core.Game) -> None:
        self.page.pop_dialog()
        self.game = game
        self.clean_found = None
        self.save_settings(game_dir=str(game.mod_dir))
        self.render()

    # ----------------------------------------------------------------- detectar

    # Pantalla Detectar: cambia según la fase (idle, preparing, running, finishing, done).
    def build_detect(self) -> ft.Control:
        builders = {"idle": self.detect_idle, "done": self.detect_done}
        return builders.get(self.phase, self.detect_running)()

    # Antes de empezar: servidor, mapa, interruptor de detección automática y botones.
    def detect_idle(self) -> ft.Control:
        self.address.label, self.address.helper = self.t("address"), self.t(
            "address_hint" if self.auto_server else "address_hint_manual"
        )
        self.map_field.label, self.map_field.helper = self.t("map"), self.t("map_hint")
        recent: dict[str, str] = {}
        for s in self.db.sessions():
            if s["server_addr"] != data.UNKNOWN and len(recent) < 5:
                recent.setdefault(s["server_addr"], s["server_name"])
        step_one: list[ft.Control] = [
            label(self.t("step_server"), size=16, bold=True, color=GOLD),
            ft.Switch(label=self.t("auto_server"), value=self.auto_server, active_color=DARK,
                      active_track_color=GOLD,
                      on_change=lambda e: self.set_auto_server(bool(e.control.value))),
            label(self.t("auto_server_on" if self.auto_server else "auto_server_off"), size=12, color=MUTED),
            ft.Row([self.address, button(self.t("check"), self.on_check, icon=ft.Icons.SEARCH)],
                   vertical_alignment=ft.CrossAxisAlignment.START),
            self.map_field, self.check_note,
        ]
        side: list[ft.Control] = []
        if recent:
            side.append(panel(ft.Column([
                label(self.t("recent"), size=14, bold=True),
                *(ft.TextButton(
                    content=ft.Column([
                        label(name or addr, bold=True, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                        *([label(addr, size=12, color=MUTED)] if name else []),
                    ], spacing=1),
                    on_click=lambda _e, a=addr: self.page.run_task(self.use_recent, a),
                    style=ft.ButtonStyle(
                        shape=ft.RoundedRectangleBorder(radius=0), alignment=ft.Alignment.CENTER_LEFT,
                        padding=ft.Padding.symmetric(horizontal=8, vertical=8),
                        side={ft.ControlState.FOCUSED: ft.BorderSide(2, TEXT)},
                    ),
                ) for addr, name in recent.items()),
            ], spacing=4, horizontal_alignment=ft.CrossAxisAlignment.STRETCH), width=290))
        no_game = self.game is None
        roots = ", ".join(self.game.roots()) if self.game else self.t("game_none")
        folder_panel = panel(ft.Row([
            ft.Column([
                label(self.t("scan_folder"), size=14, bold=True, color=GOLD),
                label(str(self.game.mod_dir) if self.game else self.t("game_none"), selectable=True),
                label(self.t("watched", roots=roots), size=12, color=MUTED),
            ], spacing=4, expand=True),
            button(self.t("game_browse"), self.on_browse_game, icon=ft.Icons.FOLDER_OPEN),
        ], spacing=14))
        notes = []
        if self.game and not self.db.load_known(self.game):
            notes.append(self.t("first_time"))
        step_two = panel(ft.Column([
            label(self.t("step_start"), size=16, bold=True, color=GOLD),
            ft.Row([
                button(self.t("start_play"), lambda: self.page.run_task(self.run_detection, True),
                       icon=ft.Icons.PLAY_ARROW, primary=True, disabled=no_game),
                button(self.t("start"), lambda: self.page.run_task(self.run_detection, False), disabled=no_game),
            ], spacing=10),
            *(label(n, size=12, color=MUTED) for n in notes),
        ], spacing=12))
        return ft.Column([
            self.heading(self.t("detect_title")),
            folder_panel,
            ft.Row([
                ft.Column([panel(ft.Column(step_one, spacing=14)), step_two], spacing=14, expand=True,
                          horizontal_alignment=ft.CrossAxisAlignment.STRETCH), *side,
            ], spacing=14, vertical_alignment=ft.CrossAxisAlignment.START),
        ], spacing=14, expand=True, scroll=ft.ScrollMode.AUTO, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)

    # Guarda la elección del interruptor y actualiza la pantalla.
    def set_auto_server(self, enabled: bool) -> None:
        self.save_settings(auto_server=enabled)
        self.render()

    async def use_recent(self, address: str) -> None:
        self.address.value = address
        await self.on_check()

    def on_address_change(self) -> None:
        self.server_name = self.check_note.value = ""
        self.address.error = None

    # Botón Consultar: pide nombre y mapa al servidor escrito.
    async def on_check(self) -> None:
        address = (self.address.value or "").strip()
        if core.parse_address(address) is None:
            self.address.error = self.t("address_bad")
            self.page.update()
            return
        self.address.error = None
        self.check_note.value, self.check_note.color = self.t("checking"), MUTED
        self.page.update()
        info = await asyncio.to_thread(core.query_server, address)
        if (self.address.value or "").strip() != address:
            return
        if info:
            self.server_name, self.map_field.value = info.name, info.map_name
            self.check_note.color = TEXT
            self.check_note.value = self.t(
                "server_answer", name=info.name or address, map=info.map_name, players=info.players,
                max=info.max_players,
            )
        else:
            self.check_note.color, self.check_note.value = RUST, self.t("server_silent")
        self.page.update()

    def alerts(self) -> list[ft.Control]:
        """Avisos por archivos que un servidor no debería cambiar."""
        names = [f"{i.root}/{i.rel_path}".lstrip("/") for i in self.live if i.category == "sensitive"]
        own = [n for n in names if n.rsplit("/", 1)[-1].lower() in core.SELF_WRITTEN]
        serious = [n for n in names if n not in own]
        boxes: list[ft.Control] = []
        if serious:
            boxes.append(ft.Container(ft.Column([
                ft.Row([ft.Icon(ft.Icons.WARNING_AMBER, color=RUST),
                        label(self.t("alert_title"), bold=True, color=RUST, expand=True)]),
                label(", ".join(self.limited(serious)), selectable=True), label(self.t("alert_help"), color=MUTED),
            ], spacing=6), padding=12, bgcolor=FIELD, border=ft.Border.all(1, RUST)))
        if own:
            boxes.append(label(self.t("alert_config", files=", ".join(own)), size=12, color=MUTED))
        return boxes

    # Cantidad y tamaño de archivos sin repetir, sin contar los sensibles.
    def counters(self) -> tuple[int, int]:
        items = {(i.root, i.rel_path): i for i in self.live if i.category != "sensitive"}
        return len(items), sum(i.size_bytes for i in items.values())

    # Mientras detecta: contador y archivos que van llegando.
    def detect_running(self) -> ft.Control:
        running = self.phase == "running"
        count, size = self.counters()
        where = " / ".join(x for x in (
            self.server_name or (self.address.value or "").strip(), (self.map_field.value or "").strip()
        ) if x)
        head: list[ft.Control] = [
            label(self.t(self.phase), size=20, bold=True, color=GOLD if running else TEXT),
            label(self.t("running_help") if running else "", color=MUTED, visible=running),
            label(where, visible=bool(where)),
        ]
        finish = button(self.t("cancel" if self.phase == "preparing" else "finish"), self.on_stop,
                        icon=ft.Icons.STOP, primary=running, disabled=self.phase == "finishing")
        feed: list[ft.Control] = [
            self.live_row(i) for i in reversed(self.live[-LIVE_ROWS:]) if i.category != "sensitive"
        ]
        return ft.Column([
            panel(ft.Row([
                ft.Column(head, spacing=5, expand=True),
                ft.Column([label(str(count), size=34, bold=True, color=GOLD), label(self.size(size), color=MUTED)],
                          spacing=0, horizontal_alignment=ft.CrossAxisAlignment.END, visible=running),
                finish,
            ], spacing=24)),
            *([label(self.offline_note, color=MUTED)] if self.offline_note else []),
            *self.alerts(),
            panel(ft.ListView(feed, spacing=0, expand=True) if feed else
                  ft.Container(label(self.t("live_empty") if running else "", color=MUTED), padding=8),
                  raised=False, padding=6, expand=True),
        ], spacing=14, expand=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)

    def live_row(self, item: core.Item) -> ft.Control:
        folder, _, name = item.rel_path.rpartition("/")
        return ft.Container(ft.Row([
            ft.Icon(ICONS[item.category], size=17, color=GOLD),
            label(name, bold=True, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS, expand=2),
            label(folder, color=MUTED, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS, expand=2),
            label(self.t(f"st_{item.status}"), width=100, color=self.status_color(item.status)),
            label(self.size(item.size_bytes), width=80, text_align=ft.TextAlign.RIGHT),
        ], spacing=12), padding=ft.Padding.symmetric(horizontal=8, vertical=6))

    def status_color(self, status: str) -> str:
        return {"incomplete": RUST, "modified": GOLD, "present": MUTED}.get(status, TEXT)

    # Resumen final, con las opciones de respaldar o ver los archivos.
    def detect_done(self) -> ft.Control:
        count, size = self.counters()
        map_name = (self.map_field.value or "").strip()
        lines: list[ft.Control] = []
        if count:
            title = self.t("done_title", files=self.files_size(count, size))
            totals = Counter(i.category for i in {
                (i.root, i.rel_path): i for i in self.live if i.category != "sensitive"
            }.values())
            lines.append(ft.Row([
                ft.Row([ft.Icon(ICONS[c], size=18, color=GOLD), label(f"{self.t(f'cat_{c}')}: {n}")], spacing=6, tight=True)
                for c, n in totals.most_common()
            ], wrap=True, spacing=20))
        else:
            title = self.t("done_none")
            lines.append(label(self.t("done_none_help"), color=MUTED))
        if self.present_count:
            lines.append(label(self.t("done_present", count=self.present_count)))
        actions: list[ft.Control] = []
        if self.session_ids:
            actions += [
                button(self.t("backup"), lambda: self.page.run_task(self.on_backup, True),
                       icon=ft.Icons.ARCHIVE, primary=True),
                button(self.t("see_files"), self.on_see_files, icon=ft.Icons.INVENTORY_2),
            ]
        elif map_name:
            actions.append(button(self.t("save_map", map=map_name),
                                  lambda: self.page.run_task(self.on_save_map), primary=True))
        actions.append(button(self.t("again"), self.on_again))
        return ft.Column([
            panel(ft.Column([
                label(title, size=20, bold=True, color=GOLD),
                label(" / ".join(x for x in (self.server_name or (self.address.value or "").strip(), map_name) if x),
                      color=MUTED),
                *lines, ft.Row(actions, wrap=True, spacing=10),
            ], spacing=12)),
            *([label(self.offline_note, color=MUTED)] if self.offline_note else []),
            *self.alerts(),
            panel(ft.ListView([self.live_row(i) for i in self.live[:LIVE_ROWS] if i.category != "sensitive"],
                              spacing=0, expand=True), raised=False, padding=6, expand=True, visible=bool(count)),
        ], spacing=14, expand=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)

    def refresh_detect(self) -> None:
        if self.view == "detect":
            self.render()

    # Botón Terminar o Cancelar: avisa al bucle de detección.
    def on_stop(self) -> None:
        self.stop.set()
        if self.phase == "running":
            self.phase = "finishing"
            self.refresh_detect()

    def on_again(self) -> None:
        self.phase = "idle"
        self.address.value = self.map_field.value = ""
        self.on_address_change()
        self.render()

    def on_see_files(self) -> None:
        self.selection = ("session", list(self.session_ids.values())[-1])
        self.category, self.limit, self.search.value = "all", PAGE_ROWS, ""
        self.go("library")

    async def on_save_map(self) -> None:
        """Registra un mapa que ya estaba en el disco, para poder respaldarlo."""
        assert self.game
        game, map_name = self.game, (self.map_field.value or "").strip()
        rel = f"maps/{core.safe_name(map_name)}.bsp"
        known = {k: v for k, v in self.db.load_known(game).items() if k[1].lower() == rel.lower()}
        items = core.DownloadWatcher(game, known, self.stop).present([rel], map_name)
        if not items:
            self.message(self.t("error"), [self.t("left_missing", count=1), rel])
            return
        self.store(items, map_name)
        self.present_count = 1
        self.render()

    def store(
        self, items: list[core.Item], map_name: str, address: str | None = None, server_name: str | None = None,
    ) -> None:
        """Guarda por servidor y mapa: si el servidor cambia de mapa, es otra sesión."""
        assert self.game
        if address is None:
            address, server_name = (self.address.value or "").strip(), self.server_name
        groups: dict[str, list[core.Item]] = {}
        for item in items:
            if item.rel_path.lower() not in core.SELF_WRITTEN:
                groups.setdefault(item.map_name or map_name, []).append(item)
        for name, group in groups.items():
            key = (address, name)
            if key not in self.session_ids:
                self.session_ids[key] = self.db.create_session(address, server_name or "", name, self.game)
            self.db.add_items(self.session_ids[key], group)

    def identify(self, address: str) -> None:
        """La consola dijo a qué servidor se conectó."""
        previous = (self.address.value or "").strip()
        # La consola informa la IP: si es la del servidor escrito, se usa lo que se escribió.
        if address == self.resolved:
            address = self.typed
        if address == previous:
            return
        self.address.value = address
        self.server_name = ""
        self.map_field.value = ""
        if not previous:
            for (old, name), session_id in list(self.session_ids.items()):
                if not old:
                    self.db.edit_session(session_id, address, "", name)
                    self.session_ids[(address, name)] = self.session_ids.pop((old, name))

    # Actualiza nombre y mapa preguntando al servidor actual.
    async def ask_server(self) -> bool:
        info = await asyncio.to_thread(core.query_server, self.address.value or "")
        if info:
            self.server_name, self.map_field.value = info.name, info.map_name
        return info is not None

    # Proceso principal. 1) Foto inicial. 2) Cada POLL_SECONDS lee la consola y busca archivos nuevos. 3) Al
    # terminar, anota lo que el servidor pidió y ya estaba en el disco.
    async def run_detection(self, launch: bool) -> None:
        address = (self.address.value or "").strip()
        if self.game is None or self.phase not in ("idle", "done") or self.busy:
            return
        if address and core.parse_address(address) is None:
            self.address.error = self.t("address_bad")
            self.page.update()
            return
        if target := core.parse_address(address):
            # Con el puerto siempre escrito, coincide con lo que informa la consola.
            address = self.address.value = f"{target[0]}:{target[1]}"
        game = self.game
        self.typed = address
        self.stop.clear()
        self.idle.clear()
        self.live, self.session_ids, self.present_count, self.offline_note = [], {}, 0, ""
        self.phase = "preparing"
        self.refresh_detect()
        try:
            tail = core.ConsoleTail(game)
            self.resolved = await asyncio.to_thread(core.resolve_address, address)
            watcher = core.DownloadWatcher(game, self.db.load_known(game), self.stop)
            offline = await self.work(self.t("preparing"), watcher.prepare)
            if self.stop.is_set():
                self.phase = "idle"
                return
            self.db.save_known(game, watcher.known)
            if offline:
                session = self.db.create_session("", "", "", game)
                self.db.add_items(session, offline)
                self.offline_note = self.t(
                    "offline", files=self.files_size(len(offline), sum(i.size_bytes for i in offline))
                )
            self.phase = "running"
            self.refresh_detect()
            if launch:
                try:
                    await asyncio.to_thread(core.launch_game, game, address)
                except OSError as exc:
                    self.message(self.t("error"), [self.t("launch_error"), str(exc)])
            # Lo que pidió cada servidor en cada mapa, y el nombre de cada servidor.
            requested: dict[tuple[str, str], dict[str, None]] = {}
            names: dict[str, str] = {}
            rounds = 0
            answers = True
            while True:
                stopped = await asyncio.to_thread(self.stop.wait, POLL_SECONDS if rounds else 0)
                paths, server = core.parse_console(await asyncio.to_thread(tail.read_new))
                if not self.auto_server:
                    server = ""  # Modo manual: vale solo la dirección escrita.
                if server:
                    self.identify(server)
                # Se pregunta en cada revisión: tras un cambio de mapa la descarga empieza enseguida.
                if (self.address.value or "").strip() and not stopped and (
                    server or answers or rounds % QUERY_EVERY == 0
                ):
                    answers = await self.ask_server()
                map_name = (self.map_field.value or "").strip()
                current = (self.address.value or "").strip()
                if self.server_name:
                    names[current] = self.server_name
                requested.setdefault((current, map_name), {}).update(dict.fromkeys(paths))
                items = await asyncio.to_thread(watcher.poll, map_name, stopped)
                if items:
                    self.store(items, map_name)
                    self.live += items
                if stopped:
                    break
                if items or server or rounds % QUERY_EVERY == 0:
                    self.refresh_detect()
                rounds += 1
            fresh = {(i.root, i.rel_path) for i in self.live}
            found: set[tuple[str, str]] = set()
            for (asked_by, map_name), paths_asked in requested.items():
                present = await asyncio.to_thread(watcher.present, list(paths_asked), map_name)
                present = [i for i in present if (i.root, i.rel_path) not in fresh]
                # Sin dirección al pedirlo: vale la que se conoce al terminar.
                if asked_by:
                    self.store(present, map_name, asked_by, names.get(asked_by, ""))
                else:
                    self.store(present, map_name)
                found |= {(i.root, i.rel_path) for i in present}
            self.present_count = len(found)
            self.db.save_known(game, watcher.known)
            self.phase = "done"
        except (OSError, sqlite3.Error) as exc:
            self.phase = "done" if self.live else "idle"
            self.fail(exc)
        finally:
            if self.phase not in ("idle", "done"):  # Error inesperado: que se pueda volver a empezar.
                self.phase = "done" if self.live else "idle"
            self.idle.set()
            self.refresh_detect()
        if self.phase == "done" and self.session_ids and self.settings.get("auto_backup"):
            await self.automatic_backup()

    # ZIP al terminar, si está activado en Ajustes.
    async def automatic_backup(self) -> None:
        assert self.game
        rows = self.selected_rows(list(self.session_ids.values()))
        while self.busy:
            await asyncio.sleep(0.3)
        try:
            chosen = await self.work(
                self.t("analyzing"), lambda p: data.select_for_backup(rows, self.game, True, p)
            )
            if chosen.files:
                await self.write(chosen, rows, True, self.backups)
            if chosen.locked:
                self.message(self.t("left_locked", count=len(chosen.locked)), self.limited(chosen.locked))
        except (OSError, data.BackupError) as exc:
            self.fail(exc)

    # ----------------------------------------------------------------- biblioteca

    def selected_ids(self) -> list[int] | None:
        if self.selection is None:
            return None
        kind, value = self.selection
        if kind == "session":
            return [value]
        return [s["id"] for s in self.db.sessions() if s["server_addr"] == value]

    def selected_rows(self, ids: list[int] | None, search: str = "") -> list[dict[str, Any]]:
        return [dict(r) for r in self.db.files(ids, search)]

    # Pantalla Biblioteca: árbol de servidores a la izquierda y tabla a la derecha.
    def build_library(self) -> ft.Control:
        sessions = self.db.sessions()
        if not sessions:
            return ft.Column([
                self.heading(self.t("library_empty"), self.t("library_empty_help")),
                ft.Row([button(self.t("nav_detect"), lambda: self.go("detect"), icon=ft.Icons.RADAR, primary=True)]),
            ], spacing=16)
        ids = {s["id"] for s in sessions}
        addresses = {s["server_addr"] for s in sessions}
        if self.selection and self.selection[1] not in (ids if self.selection[0] == "session" else addresses):
            self.selection = None
        self.search.label = self.t("search")
        servers: dict[str, list[sqlite3.Row]] = {}
        for s in sessions:
            servers.setdefault(s["server_addr"], []).append(s)
        entries: list[ft.Control] = [self.tree_row(
            None, self.t("all_servers"), sum(s["files"] for s in sessions), sum(s["bytes"] for s in sessions)
        )]
        for address, group in servers.items():
            name = next((s["server_name"] for s in group if s["server_name"]), "")
            entries.append(self.tree_row(
                ("server", address), self.server_label(address, name), sum(s["files"] for s in group),
                sum(s["bytes"] for s in group), tooltip=address if name else None,
            ))
            entries += [self.tree_row(
                ("session", s["id"]), self.map_label(s["map_name"]), s["files"], s["bytes"],
                date=s["created_at"][:16].replace("T", " "), child=True,
            ) for s in group]
        kind = self.selection[0] if self.selection else "all"
        actions: list[ft.Control] = [
            button(self.t("backup"), lambda: self.page.run_task(self.on_backup, False), icon=ft.Icons.ARCHIVE,
                   primary=True, disabled=kind == "all", tooltip=self.t("backup_pick") if kind == "all" else None),
            button(self.t("export"), self.on_export, icon=ft.Icons.DESCRIPTION),
        ]
        if kind == "session":
            actions.append(ft.PopupMenuButton(
                icon=ft.Icons.MORE_VERT, icon_color=TEXT, bgcolor=RAISED, tooltip=self.t("options"), items=[
                    ft.PopupMenuItem(self.t("edit"), icon=ft.Icons.EDIT, on_click=self.on_edit),
                    ft.PopupMenuItem(self.t("delete"), icon=ft.Icons.DELETE_OUTLINE, on_click=self.on_delete),
                ],
            ))
        self.fill_table()
        return ft.Row([
            panel(ft.ListView(entries, spacing=0, expand=True), padding=4, width=255),
            ft.Column([
                ft.Row([label(self.selection_title(sessions), size=18, bold=True, expand=True, max_lines=1,
                              overflow=ft.TextOverflow.ELLIPSIS), *actions], spacing=8),
                ft.Row([self.search]), self.chips, self.table,
            ], spacing=12, expand=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
        ], spacing=14, expand=True, vertical_alignment=ft.CrossAxisAlignment.STRETCH)

    def selection_title(self, sessions: list[sqlite3.Row]) -> str:
        if self.selection is None:
            return self.t("all_servers")
        kind, value = self.selection
        chosen = [s for s in sessions if s["id" if kind == "session" else "server_addr"] == value]
        if kind == "session":
            return self.map_label(chosen[0]["map_name"])
        return self.server_label(value, next((s["server_name"] for s in chosen if s["server_name"]), ""))

    def tree_row(
        self, key: tuple[str, Any] | None, title: str, files: int, size: int, *, date: str = "",
        child: bool = False, tooltip: str | None = None,
    ) -> ft.Control:
        active = key == self.selection

        def choose() -> None:
            self.selection, self.category, self.limit = key, "all", PAGE_ROWS
            self.render()

        detail = self.files_size(files, size)
        return ft.TextButton(
            content=ft.Column([
                label(title, bold=not child or active, size=13 if child else 14, color=GOLD if active else TEXT,
                      max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                label(f"{date}, {detail}" if date else detail, size=11, color=MUTED),
            ], spacing=1), on_click=choose, tooltip=tooltip,
            style=ft.ButtonStyle(
                shape=ft.RoundedRectangleBorder(radius=0), bgcolor=BASE if active else None,
                alignment=ft.Alignment.CENTER_LEFT,
                padding=ft.Padding.only(left=26 if child else 10, right=8, top=9, bottom=9),
                side={ft.ControlState.FOCUSED: ft.BorderSide(2, TEXT)},
            ),
        )

    # Aplica selección, búsqueda, categoría y orden a lo que muestra la tabla.
    def visible_rows(self) -> tuple[list[dict[str, Any]], Counter[str], dict[str, list[str]]]:
        rows = self.selected_rows(self.selected_ids(), self.search.value or "")
        conflicts = self.db.conflicts()
        counts = Counter(r["category"] for r in rows)
        counts["conflict"] = sum(r["rel_path"].lower() in conflicts for r in rows)
        if self.category == "conflict":
            rows = [r for r in rows if r["rel_path"].lower() in conflicts]
        elif self.category != "all":
            rows = [r for r in rows if r["category"] == self.category]
        column, reverse = self.sort
        rows.sort(
            key=lambda r: r[column] if column == "size_bytes" else
            ((r["server_name"] or r["server_addr"]) + r["map_name"]).lower() if column == "origin"
            else str(r[column]).lower(),
            reverse=reverse,
        )
        return rows, counts, conflicts

    # Arma la tabla de a PAGE_ROWS filas para que no se vuelva lenta.
    def fill_table(self) -> None:
        rows, counts, conflicts = self.visible_rows()
        total = sum(n for c, n in counts.items() if c != "conflict")
        available = [("all", total)] + [(c, counts[c]) for c in (*CATEGORIES, "conflict") if counts[c]]
        if self.category != "all" and not counts[self.category]:
            available.append((self.category, 0))
        self.chips.controls = [self.chip(name, count) for name, count in available]
        origin = not (self.selection and self.selection[0] == "session")

        def head(text: str, column: str, **size: Any) -> ft.Control:
            def order() -> None:
                self.sort = (column, not self.sort[1] if self.sort[0] == column else column == "size_bytes")
                self.fill_table()
                self.page.update()

            active = self.sort[0] == column
            return ft.Container(ft.Row([
                label(text, size=12, bold=True, color=GOLD if active else TEXT, max_lines=1),
                ft.Icon(ft.Icons.ARROW_DROP_DOWN if self.sort[1] else ft.Icons.ARROW_DROP_UP, size=16, color=GOLD,
                        visible=active),
            ], spacing=0), on_click=order, **size)

        header = ft.Container(ft.Row([
            ft.Container(width=18), head(self.t("col_file"), "rel_path", expand=5),
            head(self.t("col_status"), "status", width=95), head(self.t("col_size"), "size_bytes", width=80),
            head(self.t("col_origin"), "origin", expand=3) if origin else
            ft.Container(label(self.t("col_detail"), size=12, bold=True), expand=3),
        ], spacing=10), padding=ft.Padding.symmetric(horizontal=10, vertical=8), bgcolor=RAISED)
        lines: list[ft.Control] = [
            self.table_row(r, origin, conflicts.get(r["rel_path"].lower())) for r in rows[:self.limit]
        ]
        if len(rows) > self.limit:
            def more() -> None:
                self.limit += PAGE_ROWS
                self.fill_table()
                self.page.update()

            extra = min(PAGE_ROWS, len(rows) - self.limit)
            lines.append(ft.Row([button(self.t("more", count=extra), more)], alignment=ft.MainAxisAlignment.CENTER))
        if not rows:
            lines = [ft.Container(label(self.t("no_match"), color=MUTED), padding=14)]
        self.table.content = panel(ft.Column([
            header, ft.ListView(lines, spacing=0, expand=True),
        ], spacing=0, expand=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH), raised=False, padding=0)

    def chip(self, name: str, count: int) -> ft.Control:
        active = name == self.category

        def choose() -> None:
            self.category, self.limit = name, PAGE_ROWS
            self.fill_table()
            self.page.update()

        warn = name in ("sensitive", "conflict")
        return ft.TextButton(
            content=label(f"{self.t(f'cat_{name}')} {count}", size=12, bold=active,
                          color=DARK if active else RUST if warn else TEXT),
            on_click=choose,
            style=ft.ButtonStyle(
                shape=ft.RoundedRectangleBorder(radius=1), bgcolor=GOLD if active else PANEL,
                padding=ft.Padding.symmetric(horizontal=10, vertical=9),
                side={ft.ControlState.FOCUSED: ft.BorderSide(2, TEXT), ft.ControlState.DEFAULT: ft.BorderSide(1, DARK)},
            ),
        )

    def table_row(self, row: dict[str, Any], origin: bool, conflict: list[str] | None) -> ft.Control:
        folder, _, name = row["rel_path"].rpartition("/")
        detail = self.describe(row["meta_json"])
        first: list[ft.Control] = [label(name, bold=True, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS, expand=True)]
        if conflict:
            first.append(ft.Icon(ft.Icons.CALL_SPLIT, size=16, color=RUST,
                                 tooltip=self.t("conflict_tip", servers=", ".join(
                                     self.server_label(s) for s in conflict))))
        source = ft.Column([
            label(text, size=size, color=MUTED, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS) for text, size in (
                (self.server_label(row["server_addr"], row["server_name"]), 12), (self.map_label(row["map_name"]), 11))
        ], spacing=0, expand=3)
        return ft.Container(ft.Row([
            ft.Icon(ICONS[row["category"]], size=18, color=RUST if row["category"] == "sensitive" else GOLD,
                    tooltip=self.t(f"cat_{row['category']}")),
            ft.Column([
                ft.Row(first, spacing=6),
                label(f"{row['root']}/{folder}".strip("/"), size=11, color=MUTED, max_lines=1,
                      overflow=ft.TextOverflow.ELLIPSIS),
            ], spacing=0, expand=5),
            label(self.t(f"st_{row['status']}"), width=95, size=12, color=self.status_color(row["status"])),
            label(self.size(row["size_bytes"]), width=80, size=12),
            source if origin else label(detail, size=12, color=MUTED, expand=3, max_lines=2,
                                        overflow=ft.TextOverflow.ELLIPSIS),
        ], spacing=10), padding=ft.Padding.symmetric(horizontal=10, vertical=6),
            border=ft.Border(bottom=ft.BorderSide(1, BASE)),
            tooltip="\n".join(x for x in (row["rel_path"], detail) if x))

    def describe(self, meta_json: str) -> str:
        """Metadatos en palabras. También entiende los que guardó la v7."""
        try:
            meta = json.loads(meta_json)
        except ValueError:
            return ""
        parts = [self.t(f"m_{k}", n=meta[k]) for k in ("bones", "sequences", "textures", "entries") if k in meta]
        if "width" in meta and "height" in meta:
            parts.append(f"{meta['width']} x {meta['height']}")
        if "frames" in meta:
            parts.append(self.t("m_frames", n=meta["frames"]))
        if "duration_sec" in meta:
            parts.append(f"{meta['duration_sec']} s, {meta.get('sample_rate', 0)} Hz")
        return ", ".join(parts)

    async def on_search(self) -> None:
        # Espera a que se deje de escribir para no rearmar la tabla en cada letra.
        self.search_token += 1
        token = self.search_token
        await asyncio.sleep(0.25)
        if token == self.search_token:
            self.limit = PAGE_ROWS
            self.fill_table()
            self.page.update()

    async def on_export(self) -> None:
        rows, _, _ = self.visible_rows()
        if not rows:
            self.message(self.t("export"), [self.t("no_match")])
            return
        chosen = await self.picker.save_file(
            dialog_title=self.t("export"), file_name="archivos_cs16.txt",
            file_type=ft.FilePickerFileType.CUSTOM, allowed_extensions=["txt"],
        )
        if not chosen:
            return
        target = Path(chosen)
        if target.suffix.lower() != ".txt":
            target = target.with_name(target.name + ".txt")
        paths = list(dict.fromkeys(r["rel_path"] for r in rows))
        try:
            target.write_text("\n".join(paths) + "\n", encoding="utf-8", newline="\n")
        except OSError as exc:
            self.fail(exc)
            return
        self.message(self.t("export"), [self.t("export_done", count=len(paths), target=target)],
                     button(self.t("open_folder"), lambda: self.reveal(target)))

    def on_edit(self) -> None:
        assert self.selection
        session = next(s for s in self.db.sessions() if s["id"] == self.selection[1])
        values = ["" if v == data.UNKNOWN else v for v in (
            session["server_addr"], session["server_name"], session["map_name"])]
        fields = [text_field(self.t(k), value=v) for k, v in zip(("address", "server_name", "map"), values)]

        def save() -> None:
            self.db.edit_session(session["id"], *(f.value or "" for f in fields))
            self.page.pop_dialog()
            self.render()

        self.dialog(self.t("edit"), ft.Column([*fields], tight=True, spacing=14), [
            button(self.t("cancel"), lambda: self.page.pop_dialog()), button(self.t("save"), save, primary=True),
        ])

    def on_delete(self) -> None:
        assert self.selection
        session_id = self.selection[1]

        def delete() -> None:
            self.db.delete_session(session_id)
            self.session_ids = {k: v for k, v in self.session_ids.items() if v != session_id}
            self.selection = None
            self.page.pop_dialog()
            self.render()

        self.dialog(self.t("delete_title"), label(self.t("delete_help")), [
            button(self.t("cancel"), lambda: self.page.pop_dialog()),
            button(self.t("delete"), delete, primary=True),
        ])

    # ----------------------------------------------------------------- crear respaldo

    # Diálogo para crear un respaldo en ZIP o carpeta.
    async def on_backup(self, from_detection: bool) -> None:
        if self.busy:
            return
        ids = list(self.session_ids.values()) if from_detection else self.selected_ids()
        rows = self.selected_rows(ids)
        if not rows:
            self.message(self.t("backup"), [self.t("nothing_to_save")])
            return
        maps = {r["map_name"] for r in rows}
        title = self.server_label(rows[0]["server_addr"], next((r["server_name"] for r in rows if r["server_name"]), ""))
        if len(maps) == 1:
            title += f" / {self.map_label(maps.pop())}"
        summary = ft.Column(spacing=6, tight=True)
        destination = self.backups
        folder_text = label(str(destination), size=12, color=MUTED, expand=True, selectable=True)
        kind = ft.RadioGroup(value="zip", content=ft.Row([
            ft.Radio(value="zip", label=self.t("as_zip"), active_color=GOLD),
            ft.Radio(value="folder", label=self.t("as_folder"), active_color=GOLD),
        ], spacing=20))
        create = button(self.t("backup"), None, icon=ft.Icons.ARCHIVE, primary=True, disabled=True)
        chosen = data.Selection()

        async def analyze() -> None:
            nonlocal chosen
            create.disabled = existing.disabled = True
            summary.controls = [label(self.t("analyzing"), color=MUTED)]
            self.page.update()
            wanted = bool(existing.value)
            try:
                chosen = await self.work(
                    self.t("analyzing"), lambda p: data.select_for_backup(rows, self.game, wanted, p)
                )
            except OSError as exc:
                chosen = data.Selection()
                summary.controls = [label(str(exc), color=RUST)]
            else:
                files = self.files_size(len(chosen.files), chosen.size)
                summary.controls = [label(
                    self.t("will_save", files=files) if chosen.files else self.t("nothing_to_save"), bold=True
                ), *self.left_out(chosen)]
            existing.disabled = False
            create.disabled = not chosen.files
            self.page.update()

        async def browse() -> None:
            nonlocal destination
            if folder := await self.picker.get_directory_path(dialog_title=self.t("destination")):
                destination = Path(folder)
                folder_text.value = folder
                self.page.update()

        async def confirm() -> None:
            self.page.pop_dialog()
            try:
                target = await self.write(chosen, rows, kind.value == "zip", destination)
            except (OSError, data.BackupError) as exc:
                self.fail(exc)
                return
            saved = data.read_backup(target)
            lines = [str(target), self.files_size(len(saved.files), saved.size) if saved else ""]
            if chosen.locked:
                lines += [self.t("left_locked", count=len(chosen.locked)), *self.limited(chosen.locked)]
            self.message(self.t("backup_done"), lines,
                         button(self.t("open_folder"), lambda: self.reveal(target)))

        create.on_click = confirm
        existing = ft.Checkbox(label=self.t("with_existing"), value=True, active_color=GOLD, check_color=DARK,
                               on_change=analyze)
        self.dialog(self.t("backup_title", name=title), ft.Column([
            label(self.t("backup_format"), color=MUTED, size=12), kind,
            ft.Column([existing, ft.Container(label(self.t("with_existing_help"), size=12, color=MUTED),
                                              padding=ft.Padding.only(left=40))], spacing=0),
            label(self.t("destination"), color=MUTED, size=12),
            ft.Row([folder_text, button(self.t("change"), browse)]),
            panel(summary, raised=False, padding=12),
        ], tight=True, spacing=12,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
            [button(self.t("cancel"), lambda: self.page.pop_dialog()), create])
        await analyze()

    def left_out(self, chosen: data.Selection) -> list[ft.Control]:
        notes: list[ft.Control] = []
        for names, key in ((chosen.missing, "left_missing"), (chosen.changed, "left_changed"),
                           (chosen.incomplete, "left_incomplete"), (chosen.gone, "left_gone"),
                           (chosen.locked, "left_locked")):
            if names:
                notes.append(ft.Text(self.t(key, count=len(names)), color=RUST, size=12,
                                     tooltip="\n".join(self.limited(names, 25))))
                notes.append(label(", ".join(self.limited(names, 3)), size=11, color=MUTED))
        return notes

    async def write(self, chosen: data.Selection, rows: list[dict[str, Any]], as_zip: bool, folder: Path) -> Path:
        server = next((r["server_name"] for r in rows if r["server_name"]), rows[0]["server_addr"])
        maps = {r["map_name"] for r in rows} - {data.UNKNOWN}
        map_name = maps.pop() if len(maps) == 1 else ""
        # Los nombres con muchos símbolos quedan vacíos: en ese caso se usa la dirección.
        shown = server if core.safe_name(server) != "sin_nombre" else rows[0]["server_addr"]
        mod = Path(rows[0]["game_dir"]).name if rows[0]["game_dir"] else "cstrike"
        return await self.work(self.t("backing_up"), lambda p: data.write_backup(
            chosen.files, folder / data.backup_name(shown, map_name), as_zip=as_zip, kind="backup", mod=mod,
            server=server, map_name=map_name, progress=p, skipped=chosen.locked,
        ))

    # ----------------------------------------------------------------- limpiar

    # Pantalla Limpiar: tres formas de elegir qué borrar.
    def build_clean(self) -> ft.Control:
        game = self.game
        servers: dict[str, list[sqlite3.Row]] = {}
        for s in self.db.sessions():
            if s["server_addr"] != data.UNKNOWN:
                servers.setdefault(s["server_addr"], []).append(s)
        downloads = [r for r in game.roots() if r.lower() == f"{game.mod.lower()}_downloads"] if game else []

        def radio(value: str, text: str, disabled: bool = False) -> ft.Radio:
            return ft.Radio(value=value, label=text, active_color=GOLD, disabled=disabled,
                            label_style=ft.TextStyle(size=14, weight=ft.FontWeight.BOLD))

        def indent(*controls: ft.Control) -> ft.Control:
            return ft.Container(ft.Column(list(controls), spacing=4), padding=ft.Padding.only(left=40))

        options: list[ft.Control] = [radio("servers", self.t("clean_servers"), not servers)]
        if not servers:
            options.append(indent(label(self.t("clean_servers_none"), size=12, color=MUTED)))
        elif self.clean_source == "servers":
            options.append(indent(*(ft.Checkbox(
                label=self.server_label(a, next((s["server_name"] for s in g if s["server_name"]), "")),
                value=a in self.clean_checked, active_color=GOLD, check_color=DARK,
                on_change=lambda e, a=a: self.toggle_server(a, bool(e.control.value)),
            ) for a, g in servers.items())))
        folder = f"{game.mod if game else 'cstrike'}_downloads"
        options.append(radio("downloads", self.t("clean_downloads", folder=folder), not downloads))
        if not downloads:
            options.append(indent(label(self.t("clean_downloads_none"), size=12, color=MUTED)))
        options.append(radio("compare", self.t("clean_compare")))
        if self.clean_source == "compare":
            options.append(indent(
                label(self.t("clean_compare_help"), size=12, color=MUTED),
                ft.Row([button(self.t("clean_pick"), self.on_pick_clean, icon=ft.Icons.FOLDER_OPEN),
                        label(str(self.clean_copy.mod_dir) if self.clean_copy else "", size=12, color=MUTED,
                              expand=True)]),
            ))

        def choose(event: ft.Event[ft.RadioGroup]) -> None:
            self.clean_source = event.control.value or "servers"
            self.clean_found = None
            self.render()

        ready = game is not None and {
            "servers": bool(self.clean_checked & servers.keys()), "downloads": bool(downloads),
            "compare": self.clean_copy is not None,
        }[self.clean_source]
        left = panel(ft.Column([
            ft.RadioGroup(value=self.clean_source, on_change=choose, content=ft.Column(options, spacing=8)),
            ft.Row([button(self.t("clean_find"), self.on_find_clean, icon=ft.Icons.SEARCH,
                           primary=self.clean_found is None, disabled=not ready)]),
        ], spacing=18))
        content: list[ft.Control] = [ft.Column([left], expand=4, scroll=ft.ScrollMode.AUTO,
                                               horizontal_alignment=ft.CrossAxisAlignment.STRETCH)]
        if self.clean_found is not None:
            content.append(self.build_clean_results())
        return ft.Column([
            self.heading(self.t("clean_title"), self.t("clean_help")),
            ft.Row(content, expand=True, spacing=14, vertical_alignment=ft.CrossAxisAlignment.STRETCH),
        ], spacing=14, expand=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)

    def toggle_server(self, address: str, checked: bool) -> None:
        (self.clean_checked.add if checked else self.clean_checked.discard)(address)
        self.clean_found = None
        self.render()

    async def on_pick_clean(self) -> None:
        folder = await self.picker.get_directory_path(dialog_title=self.t("clean_pick"))
        if not folder:
            return
        copy = await asyncio.to_thread(core.resolve_game, Path(folder))
        if copy is None or (self.game and copy.mod_dir == self.game.mod_dir):
            self.message(self.t("clean_pick"), [self.t("game_bad" if copy is None else "clean_same")])
            return
        self.clean_copy, self.clean_found = copy, None
        self.render()

    async def on_find_clean(self) -> None:
        if self.busy or self.game is None:
            return
        game, copy = self.game, self.clean_copy
        self.clean_shared = 0
        self.clean_skip = set()
        try:
            if self.clean_source == "servers":
                rows = self.selected_rows(None)
                own = [r for r in rows if r["server_addr"] in self.clean_checked]
                others = [r for r in rows if r["server_addr"] not in self.clean_checked | {data.UNKNOWN}]
                self.clean_found, self.clean_shared = await self.work(
                    self.t("analyzing"), lambda p: data.downloaded_by(own, others, game, p)
                )
            elif self.clean_source == "downloads":
                self.clean_found = await self.work(self.t("analyzing"), lambda _p: data.in_downloads_folder(game))
            elif copy:
                self.clean_found = await self.work(self.t("analyzing"), lambda _p: data.not_in_clean_copy(game, copy))
        except OSError as exc:
            self.fail(exc)
        self.render()

    def clean_selected(self) -> list[data.PackFile]:
        return [f for f in self.clean_found.files if f not in self.clean_skip] if self.clean_found else []

    # Lista por categoría para marcar qué se borra.
    def build_clean_results(self) -> ft.Control:
        assert self.clean_found
        notes = []
        if self.clean_shared:
            notes.append(label(self.t("clean_shared", count=self.clean_shared), size=12, color=MUTED))
        if self.clean_found.changed:
            notes.append(label(self.t("clean_changed", count=len(self.clean_found.changed)), size=12, color=MUTED))
        if not self.clean_found.files:
            return panel(ft.Column([label(self.t("clean_empty")), *notes], spacing=8), raised=False, expand=5)
        groups: dict[str, list[data.PackFile]] = {}
        for f in self.clean_found.files:
            groups.setdefault(core.detect_category(f.rel), []).append(f)
        total = label("", size=16, bold=True, color=GOLD)
        go = button(self.t("clean_go"), self.on_clean, icon=ft.Icons.CLEANING_SERVICES, primary=True)

        def update_total() -> None:
            chosen = self.clean_selected()
            total.value = self.files_size(len(chosen), sum(f.size for f in chosen))
            go.disabled = not chosen

        def toggle(files: list[data.PackFile], checked: bool) -> None:
            (self.clean_skip.difference_update if checked else self.clean_skip.update)(files)
            tiles.controls = build_tiles()
            update_total()
            self.page.update()

        opened: set[str] = set()

        def build_tiles() -> list[ft.Control]:
            result: list[ft.Control] = []
            for category, files in groups.items():
                kept = sum(f in self.clean_skip for f in files)

                def open_group(e: ft.Event[ft.ExpansionTile], c: str = category) -> None:
                    (opened.add if e.control.expanded else opened.discard)(c)
                    tiles.controls = build_tiles()
                    self.page.update()

                children: list[ft.Control] = []
                if category in opened:
                    children = [ft.Checkbox(
                        label=f"{f.root}/{f.rel}", value=f not in self.clean_skip, active_color=GOLD, check_color=DARK,
                        label_style=ft.TextStyle(size=12), on_change=lambda e, f=f: toggle([f], bool(e.control.value)),
                    ) for f in files[:PAGE_ROWS]]
                    if len(files) > PAGE_ROWS:
                        children.append(label(self.t("and_more", count=len(files) - PAGE_ROWS), color=MUTED))
                result.append(ft.ExpansionTile(
                    key=category, expanded=category in opened, on_change=open_group,
                    leading=ft.Checkbox(
                        value=False if kept == len(files) else None if kept else True, tristate=bool(kept),
                        active_color=GOLD, check_color=DARK,
                        on_change=lambda _e, fs=files, k=kept: toggle(fs, k > 0)),
                    title=label(self.t(f"cat_{category}"), size=14, bold=True),
                    subtitle=label(self.files_size(len(files), sum(f.size for f in files)), size=12, color=MUTED),
                    icon_color=GOLD, collapsed_icon_color=MUTED,
                    controls=[ft.Column(children, spacing=0)], controls_padding=ft.Padding.only(left=30, bottom=8),
                    expanded_cross_axis_alignment=ft.CrossAxisAlignment.START, shape=ft.RoundedRectangleBorder(radius=0),
                ))
            return result

        tiles = ft.ListView(build_tiles(), expand=True, spacing=0)
        update_total()
        return ft.Column([
            panel(tiles, raised=False, padding=4, expand=True), *notes,
            panel(ft.Row([ft.Container(total, expand=True), go])),
        ], spacing=10, expand=5, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)

    # Pide confirmación, respalda, borra y ofrece deshacer.
    def on_clean(self) -> None:
        files, game = self.clean_selected(), self.game
        if not files or game is None or self.busy:
            return
        if self.phase not in ("idle", "done"):
            self.message(self.t("game_locked"), [])
            return

        async def confirm() -> None:
            self.page.pop_dialog()
            try:
                archive, failed = await self.work(self.t("backing_up"), lambda p: data.clean_files(
                    files, self.backups / data.backup_name("limpieza"), game, p
                ))
            except (OSError, data.BackupError) as exc:
                self.fail(exc)
                return
            self.clean_found = None
            self.render()
            gone = set(failed)
            removed = [f for f in files if f.rel not in gone]
            self.db.forget_known(game, removed)
            lines = [self.t("clean_done_help", files=self.files_size(len(removed), sum(f.size for f in removed))),
                     str(archive)]
            if failed:
                lines.append(self.t("clean_failed", count=len(failed)))
                lines += self.limited(failed, 5)

            async def undo() -> None:
                self.page.pop_dialog()
                if info := await asyncio.to_thread(data.read_backup, archive):
                    await self.restore(info, False)

            self.message(self.t("clean_done"), lines, button(self.t("undo"), undo, icon=ft.Icons.UNDO))

        size = self.files_size(len(files), sum(f.size for f in files))
        self.dialog(self.t("clean_confirm", files=size), label(self.t("clean_confirm_help", folder=self.backups)), [
            button(self.t("cancel"), lambda: self.page.pop_dialog()),
            button(self.t("clean_go"), confirm, primary=True),
        ])

    # ----------------------------------------------------------------- respaldos

    # Pantalla Respaldos.
    def build_backups(self) -> ft.Control:
        found = data.list_backups(self.backups)
        actions = ft.Row([
            button(self.t("open_zip"), self.on_open_zip, icon=ft.Icons.FILE_OPEN),
            button(self.t("open_folder"), self.on_open_backups, icon=ft.Icons.FOLDER_OPEN),
        ], spacing=8)
        header = ft.Row([
            ft.Container(self.heading(self.t("backups_title"), str(self.backups)), expand=True), actions,
        ])
        if not found:
            return ft.Column([header, panel(ft.Column([
                label(self.t("backups_empty"), size=16, bold=True), label(self.t("backups_empty_help"), color=MUTED),
            ], spacing=6))], spacing=14, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)
        rows: list[ft.Control] = []
        for info in found:
            where = " / ".join(x for x in (self.server_label(info.server) if info.server else "", info.map_name) if x)
            kind = self.t("kind_clean" if info.kind == "clean" else "kind_backup")
            rows.append(ft.Container(ft.Row([
                ft.Icon(ft.Icons.FOLDER if info.path.is_dir() else ft.Icons.FOLDER_ZIP, color=GOLD, size=26),
                ft.Column([
                    label(where or kind, size=14, bold=True, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                    label(info.path.name, size=11, color=MUTED, max_lines=1, overflow=ft.TextOverflow.ELLIPSIS),
                ], spacing=2, expand=4),
                label(info.created_at[:16].replace("T", " "), size=12, color=MUTED, width=125),
                label(self.files_size(len(info.files), info.size), size=12, width=150),
                button(self.t("restore"), lambda _e, i=info: self.on_restore(i), icon=ft.Icons.RESTORE,
                       disabled=self.game is None),
            ], spacing=14), padding=12, border=ft.Border(bottom=ft.BorderSide(1, BASE))))
        return ft.Column([header, panel(ft.ListView(rows, spacing=0, expand=True), raised=False, padding=0, expand=True)],
                         spacing=14, expand=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH)

    def on_open_backups(self) -> None:
        try:
            self.backups.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.fail(exc)
            return
        self.reveal(self.backups)

    async def on_open_zip(self) -> None:
        files = await self.picker.pick_files(
            dialog_title=self.t("open_zip"), file_type=ft.FilePickerFileType.CUSTOM, allowed_extensions=["zip"]
        )
        if not files or not files[0].path or self.game is None:
            return
        info = await asyncio.to_thread(data.read_backup, Path(files[0].path))
        if info:
            self.on_restore(info)
        else:
            self.message(self.t("open_zip"), [self.t("not_backup")])

    def on_restore(self, info: data.BackupInfo) -> None:
        if self.phase not in ("idle", "done"):
            self.message(self.t("game_locked"), [])
            return
        assert self.game
        replace = ft.Checkbox(label=self.t("restore_replace"), value=False, active_color=GOLD, check_color=DARK)

        async def confirm() -> None:
            self.page.pop_dialog()
            await self.restore(info, bool(replace.value))

        self.dialog(self.t("restore_title", game="Steam" if self.game.is_steam else "No Steam"), ft.Column([
            label(info.path.name, bold=True), label(self.files_size(len(info.files), info.size)),
            label(str(self.game.mod_dir), size=12, color=MUTED),
            ft.Column([replace, ft.Container(label(self.t("restore_replace_help"), size=12, color=MUTED),
                                             padding=ft.Padding.only(left=40))], spacing=0),
        ], tight=True, spacing=10), [
            button(self.t("cancel"), lambda: self.page.pop_dialog()),
            button(self.t("restore"), confirm, icon=ft.Icons.RESTORE, primary=True),
        ])

    # Restaura un respaldo y muestra el resultado.
    async def restore(self, info: data.BackupInfo, replace: bool) -> None:
        game = self.game
        if game is None or self.busy:
            return
        try:
            result = await self.work(
                self.t("restoring"), lambda p: data.restore_backup(info, game, replace, self.backups, p)
            )
        except (OSError, data.BackupError) as exc:
            self.fail(exc)
            return
        # Así lo restaurado no aparece después como descarga nueva.
        if self.db.load_known(game):
            self.db.add_known(game, result.restored)
        lines = [self.t("r_restored", count=len(result.restored))]
        lines += [self.t(key, count=n) for key, n in (
            ("r_same", result.same), ("r_different", len(result.different)), ("r_rejected", len(result.rejected)),
            ("r_damaged", len(result.damaged)),
        ) if n]
        lines += self.limited(result.damaged + result.different + result.rejected, 5)
        if result.replaced_backup:
            lines.append(str(result.replaced_backup))
        self.render()
        self.message(self.t("restore_done"), lines)

    # ----------------------------------------------------------------- ajustes

    # Pantalla Ajustes: idioma, respaldos, carpeta de datos y créditos.
    def build_settings(self) -> ft.Control:
        def language(event: ft.Event[ft.RadioGroup]) -> None:
            self.save_settings(language=event.control.value)
            self.render()

        async def folder() -> None:
            if chosen := await self.picker.get_directory_path(dialog_title=self.t("backup_folder")):
                self.save_settings(backup_dir=chosen)
                self.render()

        def block(title: str, *controls: ft.Control) -> ft.Control:
            return panel(ft.Column([label(title, size=14, bold=True, color=GOLD), *controls], spacing=10))

        return ft.Column([
            self.heading(self.t("nav_settings")),
            block(self.t("language"), ft.RadioGroup(value=self.lang, on_change=language, content=ft.Row([
                ft.Radio(value="es", label="Español", active_color=GOLD),
                ft.Radio(value="en", label="English", active_color=GOLD),
            ], spacing=20))),
            block(self.t("nav_backups"),
                  ft.Switch(label=self.t("auto_backup"), value=bool(self.settings.get("auto_backup")),
                            active_color=DARK, active_track_color=GOLD,
                            on_change=lambda e: self.save_settings(auto_backup=bool(e.control.value))),
                  label(self.t("auto_backup_help"), size=12, color=MUTED),
                  ft.Row([label(self.t("backup_folder")), label(str(self.backups), color=MUTED, expand=True, selectable=True),
                          button(self.t("change"), folder)])),
            block(self.t("data_folder"), ft.Row([
                label(str(self.folder), color=MUTED, expand=True, selectable=True),
                button(self.t("open_folder"), lambda: self.reveal(self.folder)),
            ])),
            block(self.t("credits"), label(self.t("credits_author", author=core.AUTHOR)), *(
                ft.Row([
                    label(f"{user} · {site}", bold=True),
                    label(url, size=12, color=MUTED, expand=True, selectable=True),
                    button(self.t("open_link"), lambda _e, u=url: webbrowser.open(u), icon=ft.Icons.OPEN_IN_NEW),
                ], spacing=10)
                for user, site, url in core.CREDITS
            )),
        ], spacing=14, horizontal_alignment=ft.CrossAxisAlignment.STRETCH, scroll=ft.ScrollMode.AUTO, expand=True)


# Punto de entrada de Flet.
def main(page: ft.Page) -> None:
    App(page).start_ui()


if __name__ == "__main__":
    ft.run(main)
