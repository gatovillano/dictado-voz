# -*- coding: utf-8 -*-
"""
Icono de bandeja del sistema (StatusNotifierItem + DBusMenu) nativo para Wayland/Noctalia,
con fallback automático a una mini ventana GTK3 si no hay StatusNotifierWatcher disponible.
"""

from __future__ import annotations

import logging
import os
from typing import Callable, Dict, List, Tuple

import dbus
import dbus.service
from PIL import Image, ImageDraw

logger = logging.getLogger("dictado-voz")

SNI_IFACE = "org.kde.StatusNotifierItem"
MENU_IFACE = "com.canonical.dbusmenu"
PROPS_IFACE = "org.freedesktop.DBus.Properties"


def _render_mic_pixmap(state: str, size: int = 24) -> Tuple[int, int, bytes]:
    """
    Genera un icono ARGB32 (network byte order, requerido por StatusNotifierItem IconPixmap)
    para los estados: 'idle', 'recording', 'transcribing'.
    """
    colors = {
        "idle": (59, 130, 246, 255),         # Azul listo
        "recording": (239, 68, 68, 255),     # Rojo grabando
        "transcribing": (245, 158, 11, 255), # Ámbar procesando
    }
    bg = colors.get(state, colors["idle"])
    fg = (255, 255, 255, 255)

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # Fondo circular
    pad = max(1, size // 12)
    draw.ellipse((pad, pad, size - pad - 1, size - pad - 1), fill=bg)

    # Silueta simple de micrófono o punto de grabación
    cx = size // 2
    if state == "recording":
        r = max(3, size // 5)
        draw.ellipse((cx - r, cx - r, cx + r, cx + r), fill=fg)
    elif state == "transcribing":
        r = max(1, size // 12)
        for dx in (-size // 5, 0, size // 5):
            draw.ellipse((cx + dx - r, cx - r, cx + dx + r, cx + r), fill=fg)
    else:
        # Cápsula del micrófono
        mw = max(3, size // 6)
        mh_top = size // 4
        mh_bot = int(size * 0.58)
        draw.rounded_rectangle((cx - mw, mh_top, cx + mw, mh_bot), radius=mw, fill=fg)
        # Base / pie
        draw.line((cx, mh_bot, cx, int(size * 0.76)), fill=fg, width=max(1, size // 12))
        draw.line(
            (cx - mw, int(size * 0.76), cx + mw, int(size * 0.76)),
            fill=fg,
            width=max(1, size // 12),
        )

    # Convertir RGBA -> ARGB big-endian (formato IconPixmap de StatusNotifierItem)
    raw = img.tobytes("raw", "RGBA")
    argb = bytearray(len(raw))
    for i in range(0, len(raw), 4):
        r, g, b, a = raw[i], raw[i + 1], raw[i + 2], raw[i + 3]
        argb[i] = a
        argb[i + 1] = r
        argb[i + 2] = g
        argb[i + 3] = b
    return size, size, bytes(argb)


class _DBusMenuObject(dbus.service.Object):
    """Implementación mínima de com.canonical.dbusmenu para el menú contextual del tray."""

    def __init__(
        self,
        bus: dbus.SessionBus,
        path: str,
        on_toggle: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        super().__init__(bus, path)
        self._on_toggle = on_toggle
        self._on_quit = on_quit
        self._revision = 1
        self._toggle_label = "Iniciar dictado"

    def set_toggle_label(self, label: str) -> None:
        if label == self._toggle_label:
            return
        self._toggle_label = label
        self._revision += 1
        updated = dbus.Array(
            [
                dbus.Struct(
                    (
                        dbus.Int32(1),
                        dbus.Dictionary({"label": dbus.String(self._toggle_label)}, signature="sv"),
                    ),
                    signature=None,
                )
            ],
            signature="(ia{sv})",
        )
        removed = dbus.Array([], signature="(ias)")
        self.ItemsPropertiesUpdated(updated, removed)
        self.LayoutUpdated(dbus.UInt32(self._revision), dbus.Int32(0))

    def _item_toggle(self) -> dbus.Struct:
        return dbus.Struct(
            (
                dbus.Int32(1),
                dbus.Dictionary(
                    {
                        "label": dbus.String(self._toggle_label),
                        "enabled": dbus.Boolean(True),
                        "visible": dbus.Boolean(True),
                    },
                    signature="sv",
                ),
                dbus.Array([], signature="v"),
            ),
            signature=None,
        )

    def _item_sep(self) -> dbus.Struct:
        return dbus.Struct(
            (
                dbus.Int32(2),
                dbus.Dictionary(
                    {
                        "type": dbus.String("separator"),
                        "visible": dbus.Boolean(True),
                    },
                    signature="sv",
                ),
                dbus.Array([], signature="v"),
            ),
            signature=None,
        )

    def _item_quit(self) -> dbus.Struct:
        return dbus.Struct(
            (
                dbus.Int32(3),
                dbus.Dictionary(
                    {
                        "label": dbus.String("Salir"),
                        "enabled": dbus.Boolean(True),
                        "visible": dbus.Boolean(True),
                    },
                    signature="sv",
                ),
                dbus.Array([], signature="v"),
            ),
            signature=None,
        )

    @dbus.service.method(PROPS_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface_name: str, property_name: str):
        return self.GetAll(interface_name)[property_name]

    @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface_name: str):
        if interface_name != MENU_IFACE:
            return dbus.Dictionary({}, signature="sv")
        return dbus.Dictionary(
            {
                "Version": dbus.UInt32(3),
                "TextDirection": dbus.String("ltr"),
                "Status": dbus.String("normal"),
                "IconThemePath": dbus.Array([], signature="s"),
            },
            signature="sv",
        )

    @dbus.service.method(MENU_IFACE, in_signature="iias", out_signature="u(ia{sv}av)")
    def GetLayout(self, parent_id: int, recursion_depth: int, property_names: List[str]):
        children = dbus.Array([], signature="v")
        if int(parent_id) == 0:
            children = dbus.Array(
                [self._item_toggle(), self._item_sep(), self._item_quit()],
                signature="v",
            )
        root = dbus.Struct(
            (
                dbus.Int32(0),
                dbus.Dictionary({"children-display": dbus.String("submenu")}, signature="sv"),
                children,
            ),
            signature=None,
        )
        return dbus.UInt32(self._revision), root

    @dbus.service.method(MENU_IFACE, in_signature="aias", out_signature="a(ia{sv})")
    def GetGroupProperties(self, ids: List[int], property_names: List[str]):
        res = []
        for item_id in ids:
            iid = int(item_id)
            if iid == 1:
                res.append(
                    dbus.Struct(
                        (
                            dbus.Int32(1),
                            dbus.Dictionary(
                                {
                                    "label": dbus.String(self._toggle_label),
                                    "enabled": dbus.Boolean(True),
                                    "visible": dbus.Boolean(True),
                                },
                                signature="sv",
                            ),
                        ),
                        signature=None,
                    )
                )
            elif iid == 3:
                res.append(
                    dbus.Struct(
                        (
                            dbus.Int32(3),
                            dbus.Dictionary(
                                {
                                    "label": dbus.String("Salir"),
                                    "enabled": dbus.Boolean(True),
                                    "visible": dbus.Boolean(True),
                                },
                                signature="sv",
                            ),
                        ),
                        signature=None,
                    )
                )
        return dbus.Array(res, signature="(ia{sv})")

    @dbus.service.method(MENU_IFACE, in_signature="is", out_signature="v")
    def GetProperty(self, item_id: int, name: str):
        iid = int(item_id)
        if iid == 1 and name == "label":
            return dbus.String(self._toggle_label)
        if iid == 3 and name == "label":
            return dbus.String("Salir")
        return dbus.String("")

    @dbus.service.method(MENU_IFACE, in_signature="isvu", out_signature="")
    def Event(self, item_id: int, event_id: str, data, timestamp: int):
        if str(event_id) == "clicked":
            iid = int(item_id)
            if iid == 1:
                self._on_toggle()
            elif iid == 3:
                self._on_quit()

    @dbus.service.method(MENU_IFACE, in_signature="a(isvu)", out_signature="ai")
    def EventGroup(self, events):
        for item_id, event_id, data, timestamp in events:
            self.Event(item_id, event_id, data, timestamp)
        return dbus.Array([], signature="i")

    @dbus.service.method(MENU_IFACE, in_signature="i", out_signature="b")
    def AboutToShow(self, item_id: int):
        return dbus.Boolean(False)

    @dbus.service.method(MENU_IFACE, in_signature="ai", out_signature="aiai")
    def AboutToShowGroup(self, ids):
        return dbus.Array([], signature="i"), dbus.Array([], signature="i")

    @dbus.service.signal(MENU_IFACE, signature="a(ia{sv})a(ias)")
    def ItemsPropertiesUpdated(self, updated_props, removed_props):
        pass

    @dbus.service.signal(MENU_IFACE, signature="ui")
    def LayoutUpdated(self, revision, parent):
        pass


class _StatusNotifierItem(dbus.service.Object):
    """Objeto D-Bus org.kde.StatusNotifierItem compatible con Noctalia / Waybar / KDE."""

    def __init__(
        self,
        bus: dbus.SessionBus,
        bus_name: dbus.service.BusName,
        menu_obj: _DBusMenuObject,
        on_toggle: Callable[[], None],
    ) -> None:
        super().__init__(bus_name, "/StatusNotifierItem")
        self._bus = bus
        self._menu_obj = menu_obj
        self._on_toggle = on_toggle
        self._state = "idle"
        self._tooltip_title = "Dictado por Voz"
        self._tooltip_body = "Inactivo — Clic o Ctrl+Alt+D para dictar"
        self._pixmaps: Dict[str, dbus.Array] = {
            st: dbus.Array(
                [
                    dbus.Struct((dbus.Int32(sz), dbus.Int32(sz), dbus.ByteArray(data)), signature=None)
                    for sz, _, data in (_render_mic_pixmap(st, 16), _render_mic_pixmap(st, 24), _render_mic_pixmap(st, 32))
                ],
                signature="(iiay)",
            )
            for st in ("idle", "recording", "transcribing")
        }

    def set_state(self, state: str, tooltip_body: str) -> None:
        self._state = state
        self._tooltip_body = tooltip_body
        if state == "recording":
            self._menu_obj.set_toggle_label("Detener dictado")
        elif state == "transcribing":
            self._menu_obj.set_toggle_label("Transcribiendo...")
        else:
            self._menu_obj.set_toggle_label("Iniciar dictado")
        self.NewIcon()
        self.NewToolTip()
        self.NewStatus(self._dbus_status())

    def _dbus_status(self) -> str:
        return "NeedsAttention" if self._state == "recording" else "Active"

    def _all_props(self) -> dbus.Dictionary:
        return dbus.Dictionary(
            {
                "Category": dbus.String("ApplicationStatus"),
                "Id": dbus.String("dictado-voz"),
                "Title": dbus.String("Dictado por Voz"),
                "Status": dbus.String(self._dbus_status()),
                "WindowId": dbus.UInt32(0),
                "IconName": dbus.String(""),
                "IconThemePath": dbus.String(""),
                "IconPixmap": self._pixmaps[self._state],
                "OverlayIconName": dbus.String(""),
                "OverlayIconPixmap": dbus.Array([], signature="(iiay)"),
                "AttentionIconName": dbus.String(""),
                "AttentionIconPixmap": self._pixmaps["recording"],
                "AttentionMovieName": dbus.String(""),
                "ToolTip": dbus.Struct(
                    (
                        dbus.String(""),
                        dbus.Array([], signature="(iiay)"),
                        dbus.String(self._tooltip_title),
                        dbus.String(self._tooltip_body),
                    ),
                    signature=None,
                ),
                "ItemIsMenu": dbus.Boolean(False),
                "Menu": dbus.ObjectPath("/MenuBar"),
            },
            signature="sv",
        )

    @dbus.service.method(PROPS_IFACE, in_signature="ss", out_signature="v")
    def Get(self, interface_name: str, property_name: str):
        return self.GetAll(interface_name)[property_name]

    @dbus.service.method(PROPS_IFACE, in_signature="s", out_signature="a{sv}")
    def GetAll(self, interface_name: str):
        if interface_name != SNI_IFACE:
            return dbus.Dictionary({}, signature="sv")
        return self._all_props()

    @dbus.service.method(SNI_IFACE, in_signature="ii", out_signature="")
    def Activate(self, x: int, y: int):
        self._on_toggle()

    @dbus.service.method(SNI_IFACE, in_signature="ii", out_signature="")
    def SecondaryActivate(self, x: int, y: int):
        self._on_toggle()

    @dbus.service.method(SNI_IFACE, in_signature="ii", out_signature="")
    def ContextMenu(self, x: int, y: int):
        # Los hosts modernos usan la propiedad Menu (/MenuBar) vía com.canonical.dbusmenu
        pass

    @dbus.service.method(SNI_IFACE, in_signature="is", out_signature="")
    def Scroll(self, delta: int, orientation: str):
        pass

    @dbus.service.signal(SNI_IFACE, signature="")
    def NewTitle(self):
        pass

    @dbus.service.signal(SNI_IFACE, signature="")
    def NewIcon(self):
        pass

    @dbus.service.signal(SNI_IFACE, signature="")
    def NewAttentionIcon(self):
        pass

    @dbus.service.signal(SNI_IFACE, signature="")
    def NewOverlayIcon(self):
        pass

    @dbus.service.signal(SNI_IFACE, signature="")
    def NewToolTip(self):
        pass

    @dbus.service.signal(SNI_IFACE, signature="s")
    def NewStatus(self, status: str):
        pass


class TrayController:
    """
    Controlador de bandeja del sistema:
    - Usa StatusNotifierItem (D-Bus) si org.kde.StatusNotifierWatcher está activo (Noctalia).
    - Si no hay bandeja disponible, abre una ventana flotante mínima GTK3 como fallback.
    """

    def __init__(
        self,
        hotkey_label: str,
        on_toggle: Callable[[], None],
        on_quit: Callable[[], None],
    ) -> None:
        self.hotkey_label = hotkey_label
        self.on_toggle = on_toggle
        self.on_quit = on_quit
        self.mode = "none"

        self._sni: _StatusNotifierItem | None = None
        self._bus_name = None
        self._fallback_win = None
        self._fallback_btn = None
        self._fallback_lbl = None

    def start(self) -> str:
        """Inicializa el tray o el fallback GTK. Retorna 'sni' o 'gtk-window'."""
        if self._try_start_sni():
            self.mode = "sni"
            return self.mode
        self._start_gtk_fallback()
        self.mode = "gtk-window"
        return self.mode

    def _try_start_sni(self) -> bool:
        try:
            bus = dbus.SessionBus()
            if not bus.name_has_owner("org.kde.StatusNotifierWatcher"):
                return False

            service_name = f"org.kde.StatusNotifierItem-dictado-voz-{os.getpid()}-1"
            self._bus_name = dbus.service.BusName(service_name, bus=bus)
            menu_obj = _DBusMenuObject(bus, "/MenuBar", self.on_toggle, self.on_quit)
            self._sni = _StatusNotifierItem(bus, self._bus_name, menu_obj, self.on_toggle)

            watcher = bus.get_object("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher")
            watcher_iface = dbus.Interface(watcher, "org.kde.StatusNotifierWatcher")
            watcher_iface.RegisterStatusNotifierItem(service_name)
            self.set_state("idle")
            return True
        except Exception as exc:
            logger.warning("No se pudo registrar StatusNotifierItem (%s); usando ventana fallback.", exc)
            self._sni = None
            self._bus_name = None
            return False

    def _start_gtk_fallback(self) -> None:
        import gi
        gi.require_version("Gtk", "3.0")
        from gi.repository import Gtk

        win = Gtk.Window(title="Dictado por Voz")
        win.set_default_size(240, 90)
        win.set_resizable(False)
        win.connect("delete-event", lambda *_: (self.on_quit(), True)[1])

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.set_margin_top(12)
        box.set_margin_bottom(12)
        box.set_margin_start(12)
        box.set_margin_end(12)

        lbl = Gtk.Label(label=f"Inactivo ({self.hotkey_label})")
        btn_toggle = Gtk.Button(label="Iniciar dictado")
        btn_toggle.connect("clicked", lambda *_: self.on_toggle())
        btn_quit = Gtk.Button(label="Salir")
        btn_quit.connect("clicked", lambda *_: self.on_quit())

        box.pack_start(lbl, False, False, 0)
        box.pack_start(btn_toggle, False, False, 0)
        box.pack_start(btn_quit, False, False, 0)
        win.add(box)
        win.show_all()

        self._fallback_win = win
        self._fallback_lbl = lbl
        self._fallback_btn = btn_toggle

    def set_state(self, state: str) -> None:
        """Actualiza el estado visual ('idle', 'recording', 'transcribing')."""
        tooltips = {
            "idle": f"Inactivo — Clic o {self.hotkey_label} para dictar",
            "recording": f"Grabando... — Clic o {self.hotkey_label} para detener",
            "transcribing": "Transcribiendo audio localmente...",
        }
        tip = tooltips.get(state, tooltips["idle"])

        if self._sni is not None:
            self._sni.set_state(state, tip)

        if self._fallback_lbl is not None and self._fallback_btn is not None:
            if state == "recording":
                self._fallback_lbl.set_text("Grabando audio...")
                self._fallback_btn.set_label("Detener dictado")
                self._fallback_btn.set_sensitive(True)
            elif state == "transcribing":
                self._fallback_lbl.set_text("Transcribiendo...")
                self._fallback_btn.set_label("Procesando...")
                self._fallback_btn.set_sensitive(False)
            else:
                self._fallback_lbl.set_text(f"Inactivo ({self.hotkey_label})")
                self._fallback_btn.set_label("Iniciar dictado")
                self._fallback_btn.set_sensitive(True)
