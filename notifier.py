# -*- coding: utf-8 -*-
"""Notificaciones de escritorio (notify-send / libnotify) y verificación de dependencias."""

from __future__ import annotations

import logging
import shutil
import subprocess
from typing import List, Tuple

logger = logging.getLogger("dictado-voz")


def notify(title: str, body: str = "", urgency: str = "normal", enabled: bool = True) -> None:
    """Envía una notificación de escritorio sin bloquear el hilo principal."""
    logger.info("[%s] %s: %s", urgency.upper(), title, body)
    if not enabled:
        return
    if shutil.which("notify-send"):
        try:
            subprocess.Popen(
                [
                    "notify-send",
                    "-a",
                    "Dictado por Voz",
                    "-u",
                    urgency,
                    "-t",
                    "3500",
                    title,
                    body,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            pass


def check_dependencies(insert_method: str = "auto") -> Tuple[List[str], List[str]]:
    """
    Verifica dependencias del sistema al inicio.
    Retorna (errores_criticos, advertencias).
    """
    errors: List[str] = []
    warnings: List[str] = []

    # 1. Captura de audio
    has_audio_cli = any(shutil.which(c) for c in ("pw-record", "parecord", "arecord"))
    has_sounddevice = False
    try:
        import sounddevice  # noqa: F401
        has_sounddevice = True
    except Exception:
        pass

    if not has_audio_cli and not has_sounddevice:
        errors.append(
            "No se encontró herramienta de captura de audio. "
            "Instala pipewire-utils (pw-record), pulseaudio-utils (parecord) o python-sounddevice."
        )

    # 2. Motor STT local
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        errors.append(
            "Falta el paquete Python 'faster-whisper'. "
            "Instálalo en el entorno virtual con: pip install faster-whisper"
        )

    # 3. Inserción de texto en Wayland
    has_wtype = shutil.which("wtype") is not None
    has_ydotool = shutil.which("ydotool") is not None
    has_wlcopy = shutil.which("wl-copy") is not None

    if insert_method == "wtype" and not has_wtype:
        errors.append("Método configurado 'wtype', pero 'wtype' no está instalado.")
    elif insert_method == "ydotool" and not has_ydotool:
        errors.append("Método configurado 'ydotool', pero 'ydotool' no está instalado.")
    elif insert_method == "clipboard" and not has_wlcopy:
        errors.append("Método configurado 'clipboard', pero 'wl-copy' (wl-clipboard) no está instalado.")
    elif not (has_wtype or has_ydotool or has_wlcopy):
        errors.append(
            "No hay herramienta de inserción de texto en Wayland. "
            "Instala 'wtype' (recomendado), 'ydotool' o 'wl-clipboard'."
        )

    if not has_wtype and has_wlcopy and insert_method == "auto":
        warnings.append(
            "'wtype' no está instalado; se usará ydotool o el fallback de portapapeles (wl-copy)."
        )

    if shutil.which("notify-send") is None:
        warnings.append("'notify-send' (libnotify-bin) no está instalado; los avisos solo irán a consola.")

    return errors, warnings
