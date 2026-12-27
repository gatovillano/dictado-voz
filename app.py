#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
dictado-voz: Aplicación mínima de dictado por voz offline para Linux Wayland (Noctalia).
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
from pathlib import Path

import dbus.mainloop.glib
import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

from config import CONFIG_PATH, load_config  # noqa: E402
from hotkey import GlobalHotkeyListener  # noqa: E402
from injector import TextInjectorError, insert_text  # noqa: E402
from notifier import check_dependencies, notify  # noqa: E402
from recorder import AudioRecorder, RecorderError  # noqa: E402
from stt import LocalTranscriber, TranscriberError  # noqa: E402
from tray import TrayController  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("dictado-voz")


class DictationApp:
    """Coordina tray, hotkey global, grabación, transcripción e inserción sin bloquear la UI."""

    def __init__(self) -> None:
        self.cfg = load_config()
        self._state_lock = threading.Lock()
        self._state = "idle"  # idle | recording | transcribing

        self.recorder = AudioRecorder(
            sample_rate=self.cfg.sample_rate,
            device=self.cfg.audio_device,
        )
        self.transcriber = LocalTranscriber(
            model_name=self.cfg.model,
            device=self.cfg.device,
            compute_type=self.cfg.compute_type,
            language=self.cfg.language,
        )
        self.tray = TrayController(
            hotkey_label=self.cfg.hotkey,
            on_toggle=self.request_toggle,
            on_quit=self.quit,
        )
        self.hotkey_listener = GlobalHotkeyListener(
            hotkey=self.cfg.hotkey,
            on_trigger=self.request_toggle,
        )

    def _set_state_ui(self, new_state: str) -> None:
        """Actualiza el estado visual en el hilo principal de GLib."""
        def _apply() -> bool:
            self.tray.set_state(new_state)
            return False

        GLib.idle_add(_apply)

    def request_toggle(self) -> None:
        """Punto de entrada seguro desde tray (hilo GLib) o hotkey (hilo evdev/D-Bus)."""
        with self._state_lock:
            if self._state == "transcribing":
                notify(
                    "Dictado ocupado",
                    "Espera a que termine la transcripción actual.",
                    enabled=self.cfg.notifications,
                )
                return

            if self._state == "idle":
                self._start_recording_locked()
            elif self._state == "recording":
                self._stop_and_transcribe_locked()

    def _start_recording_locked(self) -> None:
        try:
            self.recorder.start()
        except RecorderError as exc:
            self._state = "idle"
            self._set_state_ui("idle")
            notify(
                "Error de micrófono",
                str(exc),
                urgency="critical",
                enabled=self.cfg.notifications,
            )
            return

        self._state = "recording"
        self._set_state_ui("recording")
        notify(
            "Grabando dictado...",
            f"Habla ahora. Pulsa {self.cfg.hotkey} o el icono para detener.",
            enabled=self.cfg.notifications,
        )

    def _stop_and_transcribe_locked(self) -> None:
        self._state = "transcribing"
        self._set_state_ui("transcribing")
        notify(
            "Transcribiendo...",
            "Procesando audio localmente.",
            enabled=self.cfg.notifications,
        )
        worker = threading.Thread(
            target=self._transcribe_and_insert_worker,
            name="stt-worker",
            daemon=True,
        )
        worker.start()

    def _transcribe_and_insert_worker(self) -> None:
        wav_path: Path | None = None
        try:
            wav_path = self.recorder.stop()
            text = self.transcriber.transcribe(wav_path)

            if not text:
                notify(
                    "Sin texto detectado",
                    "La transcripción resultó vacía; no se insertó nada.",
                    enabled=self.cfg.notifications,
                )
                return

            method_used, warn = insert_text(
                text,
                method=self.cfg.insert_method,
                restore_clipboard=self.cfg.restore_clipboard,
            )
            logger.info("Texto insertado (%s): %s", method_used, text)
            if warn:
                notify("Dictado insertado", warn, enabled=self.cfg.notifications)

        except RecorderError as exc:
            notify(
                "Error al detener grabación",
                str(exc),
                urgency="critical",
                enabled=self.cfg.notifications,
            )
        except TranscriberError as exc:
            notify(
                "Error de transcripción",
                str(exc),
                urgency="critical",
                enabled=self.cfg.notifications,
            )
        except TextInjectorError as exc:
            notify(
                "Error al insertar texto",
                str(exc),
                urgency="critical",
                enabled=self.cfg.notifications,
            )
        except Exception as exc:
            logger.exception("Error inesperado en worker STT")
            notify(
                "Error inesperado",
                str(exc),
                urgency="critical",
                enabled=self.cfg.notifications,
            )
        finally:
            if wav_path is not None:
                self.recorder._cleanup_file(wav_path)
            with self._state_lock:
                self._state = "idle"
            self._set_state_ui("idle")

    def run(self) -> int:
        errors, warnings = check_dependencies(self.cfg.insert_method)
        for w in warnings:
            logger.warning(w)

        if errors:
            msg = "\n".join(f"- {e}" for e in errors)
            logger.error("Dependencias faltantes:\n%s", msg)
            notify(
                "Faltan dependencias en dictado-voz",
                errors[0],
                urgency="critical",
                enabled=self.cfg.notifications,
            )
            return 1

        tray_mode = self.tray.start()
        logger.info("Bandeja iniciada en modo: %s", tray_mode)
        if tray_mode == "gtk-window":
            notify(
                "Bandeja no detectada",
                "Se abrió una ventana flotante de control como fallback.",
                enabled=self.cfg.notifications,
            )

        if self.hotkey_listener.start():
            logger.info(
                "Atajo global '%s' activo (backend: %s)",
                self.cfg.hotkey,
                self.hotkey_listener.backend_name,
            )
        else:
            err = self.hotkey_listener.error_message or "No se pudo registrar el atajo global."
            logger.warning(err)
            notify(
                "Atajo global no disponible",
                err,
                urgency="normal",
                enabled=self.cfg.notifications,
            )

        logger.info(
            "Listo. Config: %s | Modelo: %s | Idioma: %s | Inserción: %s",
            CONFIG_PATH,
            self.cfg.model,
            self.cfg.language or "auto",
            self.cfg.insert_method,
        )

        # Precarga opcional en segundo plano para que el primer dictado sea inmediato
        threading.Thread(
            target=self._preload_model_safe,
            name="stt-preload",
            daemon=True,
        ).start()

        Gtk.main()
        return 0

    def _preload_model_safe(self) -> None:
        try:
            self.transcriber.ensure_loaded()
            logger.info("Modelo Whisper '%s' cargado en memoria.", self.cfg.model)
        except TranscriberError as exc:
            logger.error("Error precargando modelo: %s", exc)
            notify(
                "Error cargando modelo STT",
                str(exc),
                urgency="critical",
                enabled=self.cfg.notifications,
            )

    def quit(self) -> None:
        logger.info("Cerrando dictado-voz...")
        self.recorder.abort()
        self.hotkey_listener.stop()
        GLib.idle_add(Gtk.main_quit)


def main() -> int:
    if not os.environ.get("WAYLAND_DISPLAY"):
        logger.warning("WAYLAND_DISPLAY no está definido; algunas funciones de Wayland pueden fallar.")

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    app = DictationApp()

    def _handle_sig(_signum, _frame):
        app.quit()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    return app.run()


if __name__ == "__main__":
    sys.exit(main())
