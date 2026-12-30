"""Pruebas del motor y los respaldos. Ejecutar: python -m unittest test_cs16"""

import json
import os
import socket
import sqlite3
import struct
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import cs16_core as core
import cs16_data as data


def quiet(*_: object) -> None:
    pass


def bsp(entities: str) -> bytes:
    """Mapa mínimo: cabecera de 15 bloques y el bloque de entidades."""
    text = entities.encode() + b"\x00"
    return struct.pack("<i", 30) + struct.pack("<2i", 124, len(text)) + bytes(14 * 8) + text


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.hl = self.tmp / "Half-Life"
        for folder in ("cstrike/models", "cstrike/maps", "valve"):
            (self.hl / folder).mkdir(parents=True)
        self.write("cstrike/models/base.mdl", b"base")
        self.write("cstrike/config.cfg", b"bind")
        self.game = core.Game(self.hl / "cstrike")
        self.db = data.TrackerDB(self.tmp / "t.db")
        self.addCleanup(self.db.close)
        patcher = mock.patch.object(core, "SETTLE_SECONDS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, rel: str, content: bytes) -> Path:
        path = self.hl / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def watcher(self) -> core.DownloadWatcher:
        watcher = core.DownloadWatcher(self.game, self.db.load_known(self.game), threading.Event())
        self.offline = watcher.prepare(quiet)
        self.db.save_known(self.game, watcher.known)
        return watcher

    def rows(self, session_id: int) -> list[dict]:
        return [dict(r) for r in self.db.files([session_id])]


class WatcherTest(Base):
    def settle(self, watcher: core.DownloadWatcher) -> list[tuple[str, str, str]]:
        watcher.poll()
        return [(i.root, i.rel_path, i.status) for i in watcher.poll()]

    def test_new_file_stays_new_when_download_resumes(self) -> None:
        w = self.watcher()
        self.write("cstrike/maps/a.txt", b"1")
        self.assertEqual(self.settle(w), [("cstrike", "maps/a.txt", "new")])
        self.write("cstrike/maps/a.txt", b"12")
        self.assertEqual(self.settle(w), [("cstrike", "maps/a.txt", "new")])

    def test_same_content_with_other_date_is_not_a_change(self) -> None:
        w = self.watcher()
        os.utime(self.hl / "cstrike/models/base.mdl", (1, 1))
        self.assertEqual(self.settle(w), [])

    def test_changed_file_is_modified(self) -> None:
        w = self.watcher()
        self.write("cstrike/models/base.mdl", b"otro")
        self.assertEqual(self.settle(w), [("cstrike", "models/base.mdl", "modified")])

    def test_deleted_and_downloaded_again_is_new(self) -> None:
        w = self.watcher()
        (self.hl / "cstrike/models/base.mdl").unlink()
        w.poll()
        self.write("cstrike/models/base.mdl", b"v2")
        self.assertEqual(self.settle(w), [("cstrike", "models/base.mdl", "new")])

    def test_steam_downloads_folder_created_later(self) -> None:
        w = self.watcher()
        self.write("cstrike_downloads/sound/x.wav", b"x")
        self.write("cstrike_latam/sound/y.wav", b"y")
        self.assertEqual({r for r, _, _ in self.settle(w)}, {"cstrike_downloads", "cstrike_latam"})

    def test_truncated_and_still_writing_are_incomplete(self) -> None:
        w = self.watcher()
        self.write("cstrike/maps/cut.bsp", bsp('"wad" "x"')[:-3])
        self.assertEqual(self.settle(w), [("cstrike", "maps/cut.bsp", "incomplete")])
        path = self.write("cstrike/sound/half.wav", b"1")
        with mock.patch.object(core.time, "sleep", lambda _s: path.write_bytes(b"123")):
            self.assertEqual([i.status for i in w.poll(final=True)], ["incomplete"])
        self.assertEqual(self.settle(w), [])

    def test_offline_changes_and_first_run(self) -> None:
        self.watcher()
        self.assertEqual(self.offline, [])
        self.write("cstrike/models/later.mdl", b"x")
        self.write("cstrike/config.cfg", b"otro")
        self.watcher()
        self.assertEqual([i.rel_path for i in self.offline], ["models/later.mdl"])

    def test_sensitive_files_are_flagged(self) -> None:
        w = self.watcher()
        for rel in ("cstrike/autoexec.cfg", "cstrike/cl_dlls/client.dll", "opengl32.dll",
                    "cstrike/resource/GameMenu.res"):
            self.write(rel, b"x")
        w.poll()
        self.assertEqual({i.category for i in w.poll()}, {"sensitive"})
        self.assertEqual(len(w.known), 6)


    def test_file_locked_during_preparation_is_not_new_later(self) -> None:
        with mock.patch.object(core, "sha256_file", side_effect=PermissionError):
            w = self.watcher()
        self.assertEqual(self.settle(w), [])


class GameTest(Base):
    def test_same_folder_through_another_path_is_the_same_game(self) -> None:
        (self.tmp / "acceso").symlink_to(self.hl)
        self.assertEqual(core.resolve_game(self.tmp / "acceso"), core.resolve_game(self.hl))

    def test_console_line_read_in_two_parts(self) -> None:
        log = self.write("qconsole.log", b"")
        tail = core.ConsoleTail(self.game)
        log.write_bytes(b"Connecting to 1.2.3.4:270")
        self.assertEqual(core.parse_console(tail.read_new())[1], "")
        log.write_bytes(b"Connecting to 1.2.3.4:27042...\n")
        self.assertEqual(core.parse_console(tail.read_new())[1], "1.2.3.4:27042")

    def test_windows_path_tricks(self) -> None:
        for rel in ("models/.. /x.mdl", "models/x.dll.", "models/x.dll "):
            self.assertFalse(core.safe_rel(rel), rel)

    def test_resolve_accepts_parent_and_siblings(self) -> None:
        (self.hl / "cstrike_latam").mkdir()
        for folder in ("", "cstrike", "cstrike_latam"):
            self.assertEqual(core.resolve_game(self.hl / folder), self.game)
        self.assertIsNone(core.resolve_game(self.tmp))
        self.assertIsNone(core.resolve_game(Path("/")))

    def test_address(self) -> None:
        self.assertEqual(core.parse_address("1.2.3.4"), ("1.2.3.4", 27015))
        self.assertEqual(core.parse_address(" cs.host.com:27042 "), ("cs.host.com", 27042))
        for bad in ("", "a b", "1.2.3.4:99999", "x;quit", "-game", "1.2.3.4:1 +exec x"):
            self.assertIsNone(core.parse_address(bad), bad)

    def test_launch_no_steam(self) -> None:
        self.write("hl.exe", b"")
        with mock.patch.object(core.subprocess, "Popen") as popen:
            core.launch_game(self.game, "1.2.3.4:27042")
        self.assertEqual(
            popen.call_args.args[0][1:],
            ["-game", "cstrike", "-console", "-condebug", "+connect", "1.2.3.4:27042"],
        )

    def test_query_with_challenge(self) -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def serve() -> None:
            _, addr = server.recvfrom(100)
            server.sendto(b"\xff\xff\xff\xffA\x01\x02\x03\x04", addr)
            request, addr = server.recvfrom(100)
            if request.endswith(b"\x01\x02\x03\x04"):
                server.sendto(
                    b"\xff\xff\xff\xffI\x30Zombies\x00zm_x\x00cstrike\x00CS\x00\x0a\x00\x05\x20\x00dl", addr
                )

        threading.Thread(target=serve, daemon=True).start()
        info = core.query_server(f"127.0.0.1:{server.getsockname()[1]}")
        self.assertEqual(info, core.ServerInfo("Zombies", "zm_x", 5, 32))

    def test_old_goldsrc_reply_and_garbage(self) -> None:
        reply = b"\xff\xff\xff\xffm1.2.3.4:1\x00N\xe1\x00../../de_x.bsp\x00cstrike\x00CS\x00\x03\x10"
        self.assertEqual(core.parse_server_info(reply), core.ServerInfo("Ná", "de_x", 3, 16))
        self.assertIsNone(core.parse_server_info(b"\xff\xff\xff\xffI\x30corto"))

    def test_console(self) -> None:
        paths, server = core.parse_console(
            "Connecting to 1.2.3.4:27015...\nProcessing models\\a b.mdl\n"
            "Error: could not load file sound/x/y.wav\nsprites/z.spr\nhola\n"
            "Connection accepted by 45.235.98.52:27042"
        )
        self.assertEqual(paths, ["models/a b.mdl", "sound/x/y.wav", "sprites/z.spr"])
        self.assertEqual(server, "45.235.98.52:27042")

    def test_metadata(self) -> None:
        wav = (b"RIFF\0\0\0\0WAVEfmt " + struct.pack("<IHHIIHHHH", 20, 17, 1, 22050, 11000, 512, 4, 2, 505)
               + b"data" + struct.pack("<I", 22000))
        self.assertEqual(core.read_metadata(self.write("a.wav", wav))["duration_sec"], 2.0)
        self.assertEqual(core.read_metadata(self.write("a.spr", b"IDSP")), {})

    def test_map_dependencies(self) -> None:
        self.write("cstrike/maps/zm_x.bsp", bsp(
            '{ "wad" "\\\\half-life\\\\valve\\\\halflife.wad;\\\\x\\\\Custom.wad" "skyname" "night" }'
            '{ "model" "models/Props/Box.mdl" } { "message" "ambience/wind.wav" } { "model" "*3" }'
        ))
        self.write("cstrike/maps/zm_x.res", b'"sprites/fire.spr" // fuego\n../../evil.dll\n')
        self.write("valve/halflife.wad", b"x")
        for rel in ("custom.wad", "models/props/box.mdl", "models/props/boxT.mdl", "overviews/zm_x.txt"):
            self.write(f"cstrike/{rel}", b"x")
        for side in ("up", "dn", "lf", "rt", "ft", "bk"):
            self.write(f"cstrike/gfx/env/night{side}.bmp", b"x")
        found, missing = core.map_dependencies(self.game, "ZM_X")
        rels = {rel for _, rel in found}
        self.assertLessEqual({"maps/zm_x.bsp", "maps/zm_x.res", "custom.wad", "models/props/boxT.mdl",
                              "overviews/zm_x.txt", "gfx/env/nightup.bmp"}, rels)
        self.assertEqual(missing, ["sound/ambience/wind.wav", "sprites/fire.spr"])


class BackupTest(Base):
    def setUp(self) -> None:
        super().setUp()
        self.backups = self.tmp / "respaldos"
        watcher = self.watcher()
        self.write("cstrike_downloads/models/zm/v_knife.mdl", b"cuchillo")
        self.write("cstrike/maps/zm_x.bsp", bsp('{ "wad" "ya.wad" }'))
        watcher.poll()
        self.session = self.db.create_session("1.1.1.1:1", "Zombies", "zm_x", self.game)
        self.db.add_items(self.session, watcher.poll())
        self.write("cstrike/ya.wad", b"textura")

    def pack(self, as_zip: bool = True) -> Path:
        chosen = data.select_for_backup(self.rows(self.session), None, True, quiet)
        return data.write_backup(
            chosen.files, self.backups / "r", as_zip=as_zip, kind="backup", mod="cstrike",
            server="Zombies", map_name="zm_x", progress=quiet,
        )

    def test_zip_has_map_dependencies_under_mod_folder(self) -> None:
        with zipfile.ZipFile(self.pack()) as archive:
            self.assertEqual(set(archive.namelist()), {
                "cstrike/maps/zm_x.bsp", "cstrike/models/zm/v_knife.mdl", "cstrike/ya.wad", data.MANIFEST,
            })

    def test_zip_is_compressed(self) -> None:
        with zipfile.ZipFile(self.pack()) as archive:
            self.assertEqual({i.compress_type for i in archive.infolist()}, {zipfile.ZIP_DEFLATED})

    def test_changed_gone_and_only_downloaded(self) -> None:
        (self.hl / "cstrike/maps/zm_x.bsp").unlink()
        self.write("cstrike_downloads/models/zm/v_knife.mdl", b"de otro servidor")
        chosen = data.select_for_backup(self.rows(self.session), None, False, quiet)
        self.assertEqual((chosen.files, chosen.gone, chosen.changed),
                         ([], ["maps/zm_x.bsp"], ["models/zm/v_knife.mdl"]))

    def test_clean_then_restore(self) -> None:
        files = data.select_for_backup(self.rows(self.session), None, False, quiet).files
        archive, failed = data.clean_files(files, self.backups / "l", self.game, quiet)
        self.assertEqual(failed, [])
        self.assertFalse((self.hl / "cstrike_downloads/models/zm").exists())
        self.assertTrue((self.hl / "cstrike_downloads/models").is_dir())
        self.assertTrue((self.hl / "cstrike/models/base.mdl").is_file())
        info = data.read_backup(archive)
        assert info
        result = data.restore_backup(info, self.game, False, self.backups, quiet)
        self.assertEqual(len(result.restored), 2)
        self.assertEqual((self.hl / "cstrike_downloads/models/zm/v_knife.mdl").read_bytes(), b"cuchillo")
        # Lo restaurado no debe aparecer después como descarga nueva.
        self.db.add_known(self.game, result.restored)
        self.write("cstrike/ya.wad", b"textura")
        self.watcher()
        self.assertEqual([i.rel_path for i in self.offline], ["ya.wad"])

    def test_clean_candidates(self) -> None:
        rows = self.rows(self.session)
        chosen, shared = data.downloaded_by(rows, [{"rel_path": "Maps/zm_x.bsp"}], self.game, quiet)
        self.assertEqual(([f.rel for f in chosen.files], shared), (["models/zm/v_knife.mdl"], 1))
        self.assertEqual([f.root for f in data.in_downloads_folder(self.game).files], ["cstrike_downloads"])
        self.write("cstrike_latam/sound/propio.wav", b"idioma")
        for folder in ("models", "maps"):
            (self.tmp / "limpio/cstrike" / folder).mkdir(parents=True)
        (self.tmp / "limpio/cstrike/models/BASE.mdl").write_bytes(b"base")
        extra = data.not_in_clean_copy(self.game, core.Game(self.tmp / "limpio/cstrike"))
        self.assertEqual([f.rel for f in extra.files], ["maps/zm_x.bsp", "models/zm/v_knife.mdl", "ya.wad"])

    def test_nothing_is_deleted_if_backup_fails(self) -> None:
        files = data.select_for_backup(self.rows(self.session), None, False, quiet).files
        with mock.patch.object(data, "_verify", side_effect=data.BackupError("err_verify")):
            with self.assertRaises(data.BackupError):
                data.clean_files(files, self.backups / "l", self.game, quiet)
        self.assertTrue(all(f.path.is_file() for f in files))
        self.assertEqual(list(self.backups.iterdir()), [])

    def test_restore_respects_existing_files(self) -> None:
        info = data.read_backup(self.pack(as_zip=False))
        assert info
        self.write("cstrike/ya.wad", b"mio")
        result = data.restore_backup(info, self.game, False, self.backups, quiet)
        self.assertEqual(result.different, ["ya.wad"])
        self.assertEqual((self.hl / "cstrike/ya.wad").read_bytes(), b"mio")
        result = data.restore_backup(info, self.game, True, self.backups, quiet)
        self.assertEqual((self.hl / "cstrike/ya.wad").read_bytes(), b"textura")
        assert result.replaced_backup
        with zipfile.ZipFile(result.replaced_backup) as archive:
            self.assertEqual(archive.read("cstrike/ya.wad"), b"mio")

    def test_restore_rejects_hostile_zip(self) -> None:
        evil = self.tmp / "evil.zip"
        names = [("cstrike", "../../fuera.mdl"), ("cstrike", "cl_dlls/client.dll"), ("..", "maps/a.bsp"),
                 ("cstrike", "autoexec.cfg"), ("cstrike", "models/C:/x.mdl"), ("cstrike_/../x", "maps/a.bsp"),
                 ("cstrike", "models\\..\\..\\x.mdl"), ("valve", "models/x.mdl")]
        with zipfile.ZipFile(evil, "w") as archive:
            archive.writestr(data.MANIFEST, json.dumps({
                "app": "cs16-tracker", "kind": "backup", "mod": "cstrike", "server": "", "map": "",
                "created_at": "", "files": [{"root": a, "rel": b, "size": 1, "sha256": ""} for a, b in names],
            }))
        info = data.read_backup(evil)
        assert info
        result = data.restore_backup(info, self.game, True, self.backups, quiet)
        self.assertEqual(len(result.rejected), len(names))
        self.assertEqual(result.restored, {})


    def test_damaged_zip_gives_a_clear_error(self) -> None:
        target = self.pack()
        with zipfile.ZipFile(target) as archive:
            start = archive.getinfo("cstrike/ya.wad").header_offset
        raw = bytearray(target.read_bytes())
        raw[start + 30 + len("cstrike/ya.wad") + 2] ^= 0xFF
        target.write_bytes(raw)
        (self.hl / "cstrike/ya.wad").unlink()
        info = data.read_backup(target)
        assert info
        result = data.restore_backup(info, self.game, False, self.backups, quiet)
        self.assertEqual(result.damaged, ["ya.wad"])
        self.assertFalse((self.hl / "cstrike/ya.wad").exists())

    def test_cleaned_file_downloaded_again_while_closed_is_new(self) -> None:
        self.watcher()
        files = data.in_downloads_folder(self.game).files
        data.clean_files(files, self.backups / "l", self.game, quiet)
        self.db.forget_known(self.game, files)
        self.write("cstrike_downloads/models/zm/v_knife.mdl", b"cuchillo")
        self.watcher()
        self.assertEqual([i.rel_path for i in self.offline], ["models/zm/v_knife.mdl"])


class DatabaseTest(Base):
    def item(self, rel: str, sha: str = "a", status: str = "new") -> core.Item:
        return core.Item("cstrike", rel, core.detect_category(rel), status, 1, sha, "{}")

    def test_search_treats_underscore_literally(self) -> None:
        s = self.db.create_session("a", "", "m", self.game)
        self.db.add_items(s, [self.item("sound/vox/one.wav"), self.item("models/v_ak47.mdl")])
        self.assertEqual([r["rel_path"] for r in self.db.files(None, "v_")], ["models/v_ak47.mdl"])

    def test_conflicts_need_two_servers_and_two_contents(self) -> None:
        for server, sha in (("a", "1"), ("b", "2"), ("c", "2")):
            s = self.db.create_session(server, "", "m", self.game)
            self.db.add_items(s, [self.item("models/x.mdl", sha), self.item("models/igual.mdl")])
        self.assertEqual(self.db.conflicts(), {"models/x.mdl": ["a", "b", "c"]})

    def test_present_never_replaces_a_download(self) -> None:
        s = self.db.create_session("a", "", "m", self.game)
        self.db.add_items(s, [self.item("models/x.mdl")])
        self.db.add_items(s, [self.item("models/x.mdl", status="present")])
        self.assertEqual(self.rows(s)[0]["status"], "new")

    def test_migration_from_v7(self) -> None:
        path = self.tmp / "viejo.db"
        old = sqlite3.connect(path)
        old.executescript(
            "CREATE TABLE sessions (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL, "
            "server_addr TEXT NOT NULL, map_name TEXT NOT NULL);"
            "CREATE TABLE downloads (session_id INTEGER NOT NULL REFERENCES sessions(id), rel_path TEXT NOT NULL,"
            "category TEXT NOT NULL, status TEXT NOT NULL, size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL,"
            "meta_json TEXT NOT NULL, PRIMARY KEY (session_id, rel_path));"
            "INSERT INTO sessions VALUES (7, '2026-01-01', '1.1.1.1:1', 'zm');"
            "INSERT INTO downloads VALUES (7, 'maps/zm.bsp', 'map', 'new', 5, 'abc', '{}');"
        )
        old.close()
        for _ in range(2):  # Abrirla de nuevo no debe volver a migrar.
            db = data.TrackerDB(path)
            row = db.files()[0]
            self.assertEqual((row["root"], row["rel_path"], row["game_dir"]), ("cstrike", "maps/zm.bsp", ""))
            db.close()
        self.assertTrue((self.tmp / "viejo_v7.db").is_file())


class LockedTest(unittest.TestCase):
    def test_locked_file_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "ok.wad").write_bytes(b"abc")
            files = [data.PackFile(root / n, "cstrike", n, 3) for n in ("ok.wad", "locked.wad")]
            skipped: list[str] = []
            result = data.write_backup(
                files, root / "out", as_zip=True, kind="backup", mod="cstrike", server="",
                map_name="", progress=lambda *_: None, skipped=skipped,
            )
            info = data.read_backup(result)
            assert info
            self.assertEqual((skipped, [f["rel"] for f in info.files]), (["locked.wad"], ["ok.wad"]))


if __name__ == "__main__":
    unittest.main()
