# -*- coding: utf-8 -*-
"""Inserción de texto en el cursor activo bajo Wayland (wtype -> ydotool -> wl-copy + Ctrl+V)."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from typing import Optional, Tuple


class TextInjectorError(RuntimeError):
    """Error al insertar texto en la ventana enfocada."""


def _has(cmd: str) -> bool:
    return shutil.which(cmd) is not None


def _ydotool_socket_ready() -> bool:
    sock = os.environ.get("YDOTOOL_SOCKET")
    if sock and os.path.exists(sock):
        return True
    uid = os.getuid()
    candidates = (
        f"/run/user/{uid}/.ydotool_socket",
        "/tmp/.ydotool_socket",
    )
    return any(os.path.exists(p) for p in candidates)


def _type_with_wtype(text: str) -> None:
    # Pasar el texto por stdin ('-') evita problemas con guiones iniciales o límites de argv
    proc = subprocess.run(
        ["wtype", "-"],
        input=text.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=15,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise TextInjectorError(f"wtype falló: {err or f'código {proc.returncode}'}")


def _type_with_ydotool(text: str) -> None:
    if not _ydotool_socket_ready():
        raise TextInjectorError(
            "ydotool está instalado pero ydotoold no está activo (falta socket .ydotool_socket)."
        )
    proc = subprocess.run(
        ["ydotool", "type", "--key-delay", "5", "--file", "-"],
        input=text.encode("utf-8"),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=20,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace").strip()
        raise TextInjectorError(f"ydotool falló: {err or f'código {proc.returncode}'}")


def _paste_with_clipboard(text: str, restore_clipboard: bool = True) -> None:
    if not _has("wl-copy"):
        raise TextInjectorError("Falta 'wl-copy' (paquete wl-clipboard).")

    previous_clip: Optional[bytes] = None
    if restore_clipboard and _has("wl-paste"):
        try:
            prev = subprocess.run(
                ["wl-paste", "--no-newline"],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=1.5,
            )
            if prev.returncode == 0:
                previous_clip = prev.stdout
        except Exception:
            previous_clip = None

    # Copiar texto transcrito al portapapeles Wayland
    copy_proc = subprocess.run(
        ["wl-copy"],
        input=text.encode("utf-8"),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        timeout=3,
    )
    if copy_proc.returncode != 0:
        err = copy_proc.stderr.decode("utf-8", "replace").strip()
        raise TextInjectorError(f"wl-copy falló: {err or f'código {copy_proc.returncode}'}")

    time.sleep(0.06)

    # Simular Ctrl+V en Wayland (wtype o ydotool)
    pasted = False
    last_err = ""
    if _has("wtype"):
        res = subprocess.run(
            ["wtype", "-M", "ctrl", "-k", "v", "-m", "ctrl"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=3,
        )
        if res.returncode == 0:
            pasted = True
        else:
            last_err = res.stderr.decode("utf-8", "replace").strip()

    if not pasted and _has("ydotool") and _ydotool_socket_ready():
        # Keycodes Linux input-event-codes.h: KEY_LEFTCTRL=29, KEY_V=47
        res = subprocess.run(
            ["ydotool", "key", "29:1", "47:1", "47:0", "29:0"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=3,
        )
        if res.returncode == 0:
            pasted = True
        else:
            last_err = res.stderr.decode("utf-8", "replace").strip()

    if not pasted:
        raise TextInjectorError(
            "Texto copiado al portapapeles con wl-copy, pero no se pudo simular Ctrl+V "
            f"(instala wtype o inicia ydotoold). Detalle: {last_err or 'sin herramienta de teclas'}"
        )

    if restore_clipboard and previous_clip is not None:
        # Esperar brevemente a que la app destino lea el portapapeles antes de restaurarlo
        time.sleep(0.25)
        try:
            subprocess.run(
                ["wl-copy"],
                input=previous_clip,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        except Exception:
            pass


def insert_text(
    text: str,
    method: str = "auto",
    restore_clipboard: bool = True,
    preserve_whitespace: bool = False,
) -> Tuple[str, Optional[str]]:
    """
    Inserta `text` en el cursor activo.
    Si `preserve_whitespace` es True se conservan espacios iniciales/finales
    (útil para insertar fragmentos incrementales con separación correcta).
    Retorna (metodo_usado, advertencia_opcional).
    Lanza TextInjectorError si ningún método funciona.
    """
    if not text.strip():
        raise TextInjectorError("La transcripción está vacía; no se insertó texto.")
    clean = text if preserve_whitespace else text.strip()

    method = (method or "auto").lower().strip()

    if method == "wtype":
        if not _has("wtype"):
            raise TextInjectorError("Falta 'wtype'. Instálalo con tu gestor de paquetes.")
        _type_with_wtype(clean)
        return "wtype", None

    if method == "ydotool":
        if not _has("ydotool"):
            raise TextInjectorError("Falta 'ydotool'. Instálalo e inicia el servicio ydotoold.")
        _type_with_ydotool(clean)
        return "ydotool", None

    if method == "clipboard":
        _paste_with_clipboard(clean, restore_clipboard=restore_clipboard)
        warn = None if restore_clipboard else "El portapapeles fue reemplazado con el texto dictado."
        return "clipboard", warn

    if method != "auto":
        raise TextInjectorError(f"Método de inserción desconocido: '{method}'.")

    # Estrategia automática:
    # 1) wtype directo (nativo Wayland virtual-keyboard)
    # 2) ydotool directo (uinput, funciona también en XWayland/apps que ignoran virtual-keyboard)
    # 3) Fallback: wl-copy + Ctrl+V
    errors: list[str] = []

    if _has("wtype"):
        try:
            _type_with_wtype(clean)
            return "wtype", None
        except TextInjectorError as exc:
            errors.append(str(exc))

    if _has("ydotool") and _ydotool_socket_ready():
        try:
            _type_with_ydotool(clean)
            return "ydotool", None
        except TextInjectorError as exc:
            errors.append(str(exc))

    if _has("wl-copy"):
        try:
            _paste_with_clipboard(clean, restore_clipboard=restore_clipboard)
            warn = (
                "Se usó el fallback de portapapeles (wl-copy + Ctrl+V)."
                if restore_clipboard
                else "Se usó wl-copy + Ctrl+V (portapapeles reemplazado)."
            )
            return "clipboard", warn
        except TextInjectorError as exc:
            errors.append(str(exc))

    if not errors:
        raise TextInjectorError(
            "No hay herramienta de inserción disponible. Instala 'wtype', 'ydotool' o 'wl-clipboard'."
        )
    raise TextInjectorError(" | ".join(errors))
