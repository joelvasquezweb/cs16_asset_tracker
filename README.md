# CS 1.6 Asset Tracker 1.0

Registra lo que un servidor de Counter-Strike 1.6 te hace descargar, lo respalda por servidor y mapa (ZIP o carpeta) y limpia el juego con opción de deshacer. Funciona con Steam y No Steam.

## Uso rápido
1. Descomprimí el ZIP en una carpeta propia, fuera de la carpeta del juego.
2. Instalá Python 3.11 o superior.
3. Ejecutá `generar_exe_flet.bat`. El programa queda en `dist/`.

Para abrirlo sin generar el `.exe`:
```bash
python -m pip install -r requirements.txt
python cs16_asset_tracker_flet.py
```

## Contenido
- `cs16_asset_tracker_flet.py`: interfaz.
- `cs16_core.py`: detección, instalaciones, consulta al servidor y dependencias.
- `cs16_data.py`: historial, respaldos, limpieza y restauración.
- `cs16_texts.py`: textos en español e inglés.
- `extraer_recursos_cs.py`: saca rutas de `condump*` y `qconsole.log` a un `.txt`.
- `lanzar_cs_log.bat`: para No Steam; copialo junto a `hl.exe` para jugar guardando la consola.
- `test_cs16.py`: pruebas (`python -m unittest test_cs16`).
- `Manual_Usuario` y `Manual_Codigo`: guía completa y referencia técnica.

## Autor
Joel Vasquez
- pity alvarez en [GameBanana](https://gamebanana.com/members/1778923)
- joelvasquezweb en [GitHub](https://github.com/joelvasquezweb/)
