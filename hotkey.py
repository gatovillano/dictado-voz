# -*- coding: utf-8 -*-
"""
Atajo de teclado global en Wayland sin privilegios de root.

Estrategia:
1. XDG Desktop Portal (org.freedesktop.portal.GlobalShortcuts) si la app tiene
   un .desktop registrado o el compositor lo permite.
2. Fallback automático: lectura pasiva de dispositivos de teclado en /dev/input/event*
   (requiere pertenecer al grupo 'input', sin root).
"""

from __future__ import annotations

import fcntl
import glob
import logging
import os
import select
import struct
import threading
from typing import Callable, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("dictado-voz")

# struct input_event en Linux x86_64/arm64 (64-bit): timeval (16B) + type (H) + code (H) + value (i)
_EVENT_FORMAT = "llHHi"
_EVENT_SIZE = struct.calcsize(_EVENT_FORMAT)
_EV_KEY = 0x01

# Códigos de tecla Linux (linux/input-event-codes.h)
_KEY_CODES: Dict[str, int] = {
    "ESC": 1, "ESCAPE": 1,
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6, "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "Q": 16, "W": 17, "E": 18, "R": 19, "T": 20, "Y": 21, "U": 22, "I": 23, "O": 24, "P": 25,
    "A": 30, "S": 31, "D": 32, "F": 33, "G": 34, "H": 35, "J": 36, "K": 37, "L": 38,
    "Z": 44, "X": 45, "C": 46, "V": 47, "B": 48, "N": 49, "M": 50,
    "SPACE": 57, "TAB": 15, "ENTER": 28, "RETURN": 28,
    "F1": 59, "F2": 60, "F3": 61, "F4": 62, "F5": 63, "F6": 64,
    "F7": 65, "F8": 66, "F9": 67, "F10": 68, "F11": 87, "F12": 88,
    "INSERT": 110, "PAUSE": 119,
}

_MOD_GROUPS: Dict[str, Tuple[int, ...]] = {
    "CTRL": (29, 97),       # KEY_LEFTCTRL, KEY_RIGHTCTRL
    "CONTROL": (29, 97),
    "ALT": (56, 100),       # KEY_LEFTALT, KEY_RIGHTALT
    "SHIFT": (42, 54),      # KEY_LEFTSHIFT, KEY_RIGHTSHIFT
    "SUPER": (125, 126),    # KEY_LEFTMETA, KEY_RIGHTMETA
    "META": (125, 126),
    "WIN": (125, 126),
}


def parse_hotkey(hotkey_str: str) -> Tuple[List[Tuple[int, ...]], int]:
    """
    Convierte una cadena como 'Ctrl+Alt+D' en (lista_de_grupos_modificadores, keycode_principal).
    """
    parts = [p.strip().upper() for p in hotkey_str.split("+") if p.strip()]
    if not parts:
        raise ValueError("Atajo vacío.")

    mods: List[Tuple[int, ...]] = []
    main_key: Optional[int] = None

    for part in parts:
        if part in _MOD_GROUPS:
            group = _MOD_GROUPS[part]
            if group not in mods:
                mods.append(group)
        elif part in _KEY_CODES:
            if main_key is not None:
                raise ValueError(f"Múltiples teclas principales en '{hotkey_str}'.")
            main_key = _KEY_CODES[part]
        else:
            raise ValueError(f"Tecla no soportada en atajo: '{part}'.")

    if main_key is None:
        raise ValueError(f"Falta tecla principal en '{hotkey_str}'.")
    return mods, main_key


def _to_portal_trigger(hotkey_str: str) -> str:
    """Convierte 'Ctrl+Alt+D' al formato XDG GlobalShortcuts ('CTRL+ALT+d')."""
    parts = [p.strip() for p in hotkey_str.split("+") if p.strip()]
    out = []
    for p in parts:
        up = p.upper()
        if up in ("CTRL", "CONTROL"):
            out.append("CTRL")
        elif up == "ALT":
            out.append("ALT")
        elif up == "SHIFT":
            out.append("SHIFT")
        elif up in ("SUPER", "META", "WIN"):
            out.append("LOGO")
        else:
            out.append(p.lower() if len(p) == 1 else p)
    return "+".join(out)


class GlobalHotkeyListener:
    """Escucha un atajo global en Wayland usando Portal o /dev/input (grupo input)."""

    def __init__(
        self,
        hotkey: str,
        on_trigger: Callable[[], None],
        app_id: str = "dictado-voz",
    ) -> None:
        self.hotkey = hotkey
        self.on_trigger = on_trigger
        self.app_id = app_id
        self.backend_name: str = "ninguno"
        self.error_message: Optional[str] = None

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._portal_session_path: Optional[str] = None

    def start(self) -> bool:
        """Intenta iniciar el listener global. Retorna True si algún backend quedó activo."""
        # 1. Intentar XDG Desktop Portal GlobalShortcuts (si hay .desktop registrado)
        if self._try_start_portal():
            self.backend_name = "xdg-portal"
            return True

        # 2. Fallback: lectura directa de teclados en /dev/input/event* (grupo 'input')
        if self._try_start_evdev():
            self.backend_name = "evdev"
            return True

        return False

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        if self._portal_session_path:
            try:
                import dbus
                bus = dbus.SessionBus()
                sess = bus.get_object("org.freedesktop.portal.Desktop", self._portal_session_path)
                dbus.Interface(sess, "org.freedesktop.portal.Session").Close()
            except Exception:
                pass
            self._portal_session_path = None

    def _try_start_portal(self) -> bool:
        """Intenta registrar el atajo vía org.freedesktop.portal.GlobalShortcuts."""
        try:
            import dbus
            from gi.repository import GLib
        except ImportError:
            return False

        try:
            bus = dbus.SessionBus()
            portal = bus.get_object("org.freedesktop.portal.Desktop", "/org/freedesktop/portal/desktop")
            introspect = dbus.Interface(portal, "org.freedesktop.DBus.Introspectable").Introspect()
            if "org.freedesktop.portal.GlobalShortcuts" not in introspect:
                return False

            # Registrar app_id si existe .desktop instalado; si falla, el portal rechazará CreateSession
            try:
                reg = dbus.Interface(portal, "org.freedesktop.host.portal.Registry")
                reg.Register(self.app_id, {})
            except dbus.DBusException:
                return False

            gs = dbus.Interface(portal, "org.freedesktop.portal.GlobalShortcuts")
            sender = bus.get_unique_name().replace(":", "").replace(".", "_")
            req_token = f"dictado_req_{os.getpid()}"
            sess_token = f"dictado_sess_{os.getpid()}"
            req_path = f"/org/freedesktop/portal/desktop/request/{sender}/{req_token}"

            done = threading.Event()
            state: Dict[str, object] = {"ok": False}

            def on_create_resp(code, results):
                if int(code) == 0 and "session_handle" in results:
                    sess_handle = str(results["session_handle"])
                    self._portal_session_path = sess_handle
                    bind_tok = f"dictado_bind_{os.getpid()}"
                    bind_req = f"/org/freedesktop/portal/desktop/request/{sender}/{bind_tok}"

                    def on_bind_resp(bcode, _bres):
                        state["ok"] = int(bcode) == 0
                        done.set()

                    bus.add_signal_receiver(
                        on_bind_resp,
                        signal_name="Response",
                        dbus_interface="org.freedesktop.portal.Request",
                        path=bind_req,
                    )
                    shortcuts = dbus.Array(
                        [
                            dbus.Struct(
                                (
                                    dbus.String("toggle-dictation"),
                                    dbus.Dictionary(
                                        {
                                            "description": dbus.String("Iniciar o detener dictado por voz"),
                                            "preferred_trigger": dbus.String(_to_portal_trigger(self.hotkey)),
                                        },
                                        signature="sv",
                                    ),
                                ),
                                signature=None,
                            )
                        ],
                        signature="(sa{sv})",
                    )
                    gs.BindShortcuts(sess_handle, shortcuts, "", {"handle_token": bind_tok})
                else:
                    done.set()

            bus.add_signal_receiver(
                on_create_resp,
                signal_name="Response",
                dbus_interface="org.freedesktop.portal.Request",
                path=req_path,
            )

            def on_activated(session_handle, shortcut_id, _timestamp, _options):
                if str(session_handle) == self._portal_session_path and str(shortcut_id) == "toggle-dictation":
                    self.on_trigger()

            bus.add_signal_receiver(
                on_activated,
                signal_name="Activated",
                dbus_interface="org.freedesktop.portal.GlobalShortcuts",
            )

            gs.CreateSession({"handle_token": req_token, "session_handle_token": sess_token})

            # Procesar eventos GLib brevemente para completar el handshake sin bloquear indefinidamente
            ctx = GLib.MainContext.default()
            for _ in range(40):
                if done.is_set():
                    break
                while ctx.pending():
                    ctx.iteration(False)
                threading.Event().wait(0.025)

            return bool(state["ok"])
        except Exception as exc:
            logger.debug("Portal GlobalShortcuts no disponible: %s", exc)
            return False

    def _find_keyboard_fds(self, main_key: int) -> List[Tuple[int, str]]:
        """Abre en solo lectura los dispositivos /dev/input/event* que tengan teclas de teclado."""
        fds: List[Tuple[int, str]] = []
        for path in sorted(glob.glob("/dev/input/event*")):
            fd = -1
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                name_buf = bytearray(256)
                fcntl.ioctl(fd, 0x80FF4506, name_buf)  # EVIOCGNAME(255)
                dev_name = name_buf.split(b"\x00", 1)[0].decode("utf-8", "replace")

                # Ignorar dispositivos virtuales de inyección para evitar bucles
                lower_name = dev_name.lower()
                if "ydotool" in lower_name or "wtype" in lower_name:
                    os.close(fd)
                    continue

                evbits = bytearray(8)
                fcntl.ioctl(fd, 0x80084520, evbits)  # EVIOCGBIT(0, 8)
                ev_mask = int.from_bytes(evbits, "little")
                if not (ev_mask & (1 << _EV_KEY)):
                    os.close(fd)
                    continue

                keybits = bytearray(96)
                fcntl.ioctl(fd, 0x80604521, keybits)  # EVIOCGBIT(EV_KEY, 96)
                has_main = bool(keybits[main_key // 8] & (1 << (main_key % 8)))
                if not has_main:
                    os.close(fd)
                    continue

                fds.append((fd, dev_name))
            except OSError:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        return fds

    def _try_start_evdev(self) -> bool:
        try:
            mod_groups, main_key = parse_hotkey(self.hotkey)
        except ValueError as exc:
            self.error_message = f"Atajo inválido '{self.hotkey}': {exc}"
            return False

        fds = self._find_keyboard_fds(main_key)
        if not fds:
            self.error_message = (
                "No se pudo acceder a /dev/input/event* para el atajo global. "
                "Añade tu usuario al grupo 'input' (sudo usermod -aG input $USER) "
                "o configura un atajo en tu compositor Wayland."
            )
            return False

        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._evdev_loop,
            args=(fds, mod_groups, main_key),
            name="hotkey-evdev",
            daemon=True,
        )
        self._thread.start()
        return True

    def _evdev_loop(
        self,
        fds: List[Tuple[int, str]],
        mod_groups: List[Tuple[int, ...]],
        main_key: int,
    ) -> None:
        fd_map = {fd: name for fd, name in fds}
        pressed_per_fd: Dict[int, Set[int]] = {fd: set() for fd in fd_map}
        combo_latched = False

        try:
            while not self._stop_event.is_set() and fd_map:
                readable, _, _ = select.select(list(fd_map.keys()), [], [], 0.25)
                for fd in readable:
                    try:
                        data = os.read(fd, _EVENT_SIZE * 32)
                    except BlockingIOError:
                        continue
                    except OSError:
                        # Dispositivo desconectado
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                        fd_map.pop(fd, None)
                        pressed_per_fd.pop(fd, None)
                        continue

                    if not data:
                        continue

                    pressed = pressed_per_fd[fd]
                    for offset in range(0, len(data) - _EVENT_SIZE + 1, _EVENT_SIZE):
                        _sec, _usec, ev_type, code, value = struct.unpack_from(
                            _EVENT_FORMAT, data, offset
                        )
                        if ev_type != _EV_KEY:
                            continue

                        if value == 1:  # key down
                            pressed.add(code)
                        elif value == 0:  # key up
                            pressed.discard(code)
                            if code == main_key:
                                combo_latched = False
                        # value == 2 es autorepeat: ignorar para no disparar múltiples toggles

                        # Comprobar estado combinado en todos los teclados conectados
                        all_pressed: Set[int] = set()
                        for s in pressed_per_fd.values():
                            all_pressed.update(s)

                        mods_ok = all(any(k in all_pressed for k in grp) for grp in mod_groups)
                        main_ok = main_key in all_pressed

                        if mods_ok and main_ok and not combo_latched:
                            combo_latched = True
                            try:
                                self.on_trigger()
                            except Exception as exc:
                                logger.exception("Error en callback de hotkey: %s", exc)
                        elif not main_ok:
                            combo_latched = False
        finally:
            for fd in list(fd_map.keys()):
                try:
                    os.close(fd)
                except OSError:
                    pass
