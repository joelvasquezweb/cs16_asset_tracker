"""Junta en un .txt las rutas de recursos nombradas en los registros de consola de CS 1.6."""

import argparse
from pathlib import Path

from cs16_core import parse_console


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "cstrike_dir", nargs="?", default=".", type=Path,
        help="Carpeta con los condump* o qconsole.log (por defecto: la actual).",
    )
    parser.add_argument(
        "-o", "--output", default="recursos_servidor.txt", type=Path,
        help="Archivo .txt de salida (por defecto: recursos_servidor.txt).",
    )
    args = parser.parse_args()
    folder: Path = args.cstrike_dir.resolve()
    logs = sorted(
        (p for pattern in ("condump*.log", "condump*.txt", "qconsole.log") for p in folder.glob(pattern)),
        key=lambda p: p.stat().st_mtime,
    )
    if not logs:
        print(f"[AVISO] No se encontraron registros de consola en: {folder}")
        return
    paths: dict[str, None] = {}
    for log in logs:
        paths.update(dict.fromkeys(parse_console(log.read_text(encoding="latin-1"))[0]))
    output: Path = args.output.resolve()
    output.write_text("".join(f"{p}\n" for p in paths), encoding="utf-8", newline="\n")
    print(f"Registros leídos: {len(logs)}\nRutas únicas: {len(paths)}\nGuardado en: {output}")


if __name__ == "__main__":
    main()
