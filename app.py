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

# Signos que no deben llevar un espacio delante al insertar fragmentos incrementales.
_NO_SPACE_BEFORE = set(".,;:!?)]}%…»”’\"'")
_STRIP_PUNCT = ".,;:!?¿¡()[]{}\"'«»“”‘’—–-… "


def _norm_word(word: str) -> str:
    """Normaliza una palabra para detectar solapamientos en bordes de ventana."""
    return word.strip(_STRIP_PUNCT).lower()


def _strip_committed_overlap(
    candidates: list[tuple[float, float, str]],
    committed_tail: list[str],
    max_overlap: int = 4,
) -> list[tuple[float, float, str]]:
    """Elimina cualquier prefijo de `candidates` que ya esté al final de `committed_tail`."""
    if not candidates or not committed_tail:
        return candidates
    tail_norm = [_norm_word(w) for w in committed_tail]
    cand_norm = [_norm_word(w[2]) for w in candidates]
    limit = min(max_overlap, len(tail_norm), len(cand_norm))
    for k in range(limit, 0, -1):
        if tail_norm[-k:] == cand_norm[:k] and any(tail_norm[-k:]):
            return candidates[k:]
    return candidates


def _local_agreement_prefix(
    prev_words: list[tuple[float, float, str]],
    curr_words: list[tuple[float, float, str]],
    cutoff_s: float,
) -> list[tuple[float, float, str]]:
    """
    Devuelve el prefijo común estable entre dos pasadas consecutivas (LocalAgreement-2)
    cuyas palabras terminan antes de `cutoff_s`.
    """
    stable: list[tuple[float, float, str]] = []
    for prev_w, curr_w in zip(prev_words, curr_words):
        if curr_w[1] > cutoff_s:
            break
        if prev_w[2] == curr_w[2]:
            stable.append(curr_w)
        else:
            break
    return stable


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
            cpu_threads=self.cfg.cpu_threads,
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

        # Estado de la transcripción en tiempo real (protegido por _rt_lock)
        self._rt_lock = threading.Lock()
        self._rt_stop = threading.Event()
        self._rt_thread: threading.Thread | None = None
        self._rt_window_start_s = 0.0
        self._rt_committed_end_s = 0.0
        self._rt_committed_tail: list[str] = []
        self._rt_prev_words: list[tuple[float, float, str]] = []
        self._rt_context = ""
        self._rt_inserted_any = False
        self._rt_failed = False
        self._rt_warn_notified = False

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

        self._rt_stop.clear()
        self._rt_window_start_s = 0.0
        self._rt_committed_end_s = 0.0
        self._rt_committed_tail = []
        self._rt_prev_words = []
        self._rt_context = ""
        self._rt_inserted_any = False
        self._rt_failed = False
        self._rt_warn_notified = False
        self._rt_thread = None
        if self.cfg.realtime and float(self.cfg.realtime_interval) > 0:
            self._rt_thread = threading.Thread(
                target=self._realtime_worker,
                name="stt-realtime",
                daemon=True,
            )
            self._rt_thread.start()

        if self.cfg.realtime:
            body = f"Habla ahora; el texto aparecerá en vivo. Pulsa {self.cfg.hotkey} o el icono para detener."
        else:
            body = f"Habla ahora. Pulsa {self.cfg.hotkey} o el icono para detener."
        notify(
            "Grabando dictado...",
            body,
            enabled=self.cfg.notifications,
        )

    def _stop_and_transcribe_locked(self) -> None:
        self._state = "transcribing"
        self._rt_stop.set()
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

    @staticmethod
    def _fragment_for_insert(text: str, already_inserted: bool) -> str:
        """Añade el espacio separador entre fragmentos incrementales."""
        fragment = text.strip()
        if not fragment:
            return ""
        if already_inserted and fragment[0] not in _NO_SPACE_BEFORE:
            return " " + fragment
        return fragment

    @staticmethod
    def _updated_context(context: str, text: str) -> str:
        """Conserva las últimas ~30 palabras como prompt para el siguiente bloque."""
        words = (context + " " + text).split()
        return " ".join(words[-30:])

    def _realtime_worker(self) -> None:
        """Bucle en segundo plano que transcribe e inserta audio mientras se graba."""
        interval = max(0.3, float(self.cfg.realtime_interval))
        while not self._rt_stop.wait(interval):
            if self._rt_failed:
                break
            try:
                self._realtime_step()
            except TranscriberError as exc:
                if self._rt_stop.is_set():
                    break
                self._rt_failed = True
                logger.error("Error en transcripción en tiempo real: %s", exc)
                notify(
                    "Error de transcripción en vivo",
                    str(exc),
                    urgency="critical",
                    enabled=self.cfg.notifications,
                )
                break
            except TextInjectorError as exc:
                if self._rt_stop.is_set():
                    break
                self._rt_failed = True
                logger.error("Error insertando texto en tiempo real: %s", exc)
                notify(
                    "Error al insertar texto en vivo",
                    str(exc),
                    urgency="critical",
                    enabled=self.cfg.notifications,
                )
                break
            except Exception as exc:
                if self._rt_stop.is_set():
                    break
                self._rt_failed = True
                logger.exception("Error inesperado en transcripción en tiempo real")
                notify(
                    "Error inesperado en dictado en vivo",
                    str(exc),
                    urgency="critical",
                    enabled=self.cfg.notifications,
                )
                break

    def _realtime_step(self) -> None:
        """
        Procesa la ventana de audio activa y confirma palabras estables mediante
        LocalAgreement-2 (dos pasadas consecutivas idénticas antes del margen de seguridad),
        manteniendo contexto acústico a la izquierda para máxima precisión.
        """
        with self._rt_lock:
            if self._rt_stop.is_set() or self._rt_failed:
                return

            audio = self.recorder.snapshot_audio()
            sample_rate = self.cfg.sample_rate
            total_duration = len(audio) / float(sample_rate)

            window_start_s = self._rt_window_start_s
            window_start_samples = min(int(round(window_start_s * sample_rate)), len(audio))
            window = audio[window_start_samples:]
            window_duration = len(window) / float(sample_rate)

            min_chunk = 0.8
            commit_delay = max(0.2, float(self.cfg.realtime_commit_delay))
            max_chunk = max(6.0, float(self.cfg.realtime_max_chunk))
            left_overlap_s = 2.0

            if window_duration < min_chunk:
                return

            raw_words = self.transcriber.transcribe_words(
                window,
                sample_rate=sample_rate,
                initial_prompt=self._rt_context or None,
                beam_size=2,
            )

            # Convertir timestamps a tiempo absoluto desde el inicio de la grabación.
            abs_words = [
                (st + window_start_s, en + window_start_s, txt)
                for st, en, txt in raw_words
                if txt
            ]

            if not abs_words:
                if window_duration >= max_chunk:
                    # Solo silencio prolongado: avanzar la ventana dejando 1.5s de margen.
                    self._rt_window_start_s = max(window_start_s, total_duration - 1.5)
                    self._rt_prev_words = []
                return

            # Quedarnos solo con palabras posteriores a lo ya confirmado.
            if self._rt_inserted_any:
                candidates = [w for w in abs_words if w[1] > self._rt_committed_end_s + 0.03]
                candidates = _strip_committed_overlap(candidates, self._rt_committed_tail)
            else:
                candidates = abs_words

            if not candidates:
                self._rt_prev_words = []
                if window_duration >= max_chunk:
                    self._rt_window_start_s = max(window_start_s, self._rt_committed_end_s - left_overlap_s)
                return

            cutoff = total_duration - commit_delay
            committed = _local_agreement_prefix(self._rt_prev_words, candidates, cutoff)

            # Si la ventana alcanzó max_chunk sin acuerdo en el prefijo (habla continua larga),
            # confirmamos todo lo que ya esté antes de `cutoff` para poder deslizar la ventana.
            if not committed and window_duration >= max_chunk:
                committed = [w for w in candidates if w[1] <= cutoff]
                if not committed and len(candidates) > 2:
                    committed = candidates[:-2]

            if committed:
                text = " ".join(w[2] for w in committed).strip()
                if text:
                    fragment = self._fragment_for_insert(text, self._rt_inserted_any)
                    method_used, warn = insert_text(
                        fragment,
                        method=self.cfg.insert_method,
                        restore_clipboard=self.cfg.restore_clipboard,
                        preserve_whitespace=True,
                    )
                    self._rt_inserted_any = True
                    self._rt_context = self._updated_context(self._rt_context, text)
                    self._rt_committed_tail = (self._rt_committed_tail + [w[2] for w in committed])[-10:]
                    logger.info("Texto en vivo insertado (%s): %s", method_used, text)
                    if warn and not self._rt_warn_notified:
                        self._rt_warn_notified = True
                        notify("Dictado en vivo", warn, enabled=self.cfg.notifications)

                self._rt_committed_end_s = max(self._rt_committed_end_s, committed[-1][1])
                self._rt_prev_words = candidates[len(committed):]
            else:
                self._rt_prev_words = candidates

            # Deslizar la ventana solo cuando crece por encima de max_chunk,
            # manteniendo siempre `left_overlap_s` segundos de contexto acústico previo.
            if total_duration - self._rt_window_start_s >= max_chunk and self._rt_committed_end_s > left_overlap_s:
                new_start = max(self._rt_window_start_s, self._rt_committed_end_s - left_overlap_s)
                if new_start > self._rt_window_start_s + 0.5:
                    self._rt_window_start_s = new_start

    def _transcribe_remaining_realtime(
        self,
        wav_path: Path,
        inserted_any: bool,
    ) -> bool:
        """Transcribe e inserta únicamente las palabras restantes al detener la grabación."""
        full_audio = LocalTranscriber.load_wav_float32(wav_path)
        with self._rt_lock:
            committed_end_s = self._rt_committed_end_s
            committed_tail = list(self._rt_committed_tail)
            context = self._rt_context

        sample_rate = self.cfg.sample_rate
        total_duration = len(full_audio) / float(sample_rate)
        if total_duration < 0.15:
            return inserted_any

        # Si no se insertó nada en vivo, transcribir el archivo completo directamente.
        if not inserted_any:
            text = self.transcriber.transcribe(wav_path, sample_rate=sample_rate)
            if not text:
                return False
            method_used, warn = insert_text(
                text,
                method=self.cfg.insert_method,
                restore_clipboard=self.cfg.restore_clipboard,
            )
            logger.info("Texto final insertado (%s): %s", method_used, text)
            if warn:
                notify("Dictado insertado", warn, enabled=self.cfg.notifications)
            return True

        # Re-transcribir solo la cola con 2.5 s de contexto acústico a la izquierda
        # y filtrar estrictamente lo posterior a `committed_end_s` + deduplicación por palabras.
        tail_start_s = max(0.0, committed_end_s - 2.5)
        tail_start_samples = min(int(round(tail_start_s * sample_rate)), len(full_audio))
        tail_audio = full_audio[tail_start_samples:]
        if len(tail_audio) / float(sample_rate) < 0.15:
            return inserted_any

        raw_words = self.transcriber.transcribe_words(
            tail_audio,
            sample_rate=sample_rate,
            initial_prompt=context or None,
            beam_size=5,
        )
        abs_words = [
            (st + tail_start_s, en + tail_start_s, txt)
            for st, en, txt in raw_words
            if txt
        ]
        remaining = [w for w in abs_words if w[1] > committed_end_s + 0.03]
        remaining = _strip_committed_overlap(remaining, committed_tail)

        text = " ".join(w[2] for w in remaining).strip()
        if not text:
            return inserted_any

        fragment = self._fragment_for_insert(text, inserted_any)
        method_used, warn = insert_text(
            fragment,
            method=self.cfg.insert_method,
            restore_clipboard=self.cfg.restore_clipboard,
            preserve_whitespace=True,
        )
        logger.info("Texto final insertado (%s): %s", method_used, text)
        if warn and not (inserted_any and self._rt_warn_notified):
            notify("Dictado insertado", warn, enabled=self.cfg.notifications)
        return True

    def _transcribe_and_insert_worker(self) -> None:
        wav_path: Path | None = None
        try:
            wav_path = self.recorder.stop()

            if self.cfg.realtime and float(self.cfg.realtime_interval) > 0:
                rt_thread = self._rt_thread
                self._rt_thread = None
                if rt_thread is not None:
                    rt_thread.join(timeout=45.0)

                with self._rt_lock:
                    inserted_any = self._rt_inserted_any
                inserted_any = self._transcribe_remaining_realtime(wav_path, inserted_any)
                if not inserted_any:
                    notify(
                        "Sin texto detectado",
                        "La transcripción resultó vacía; no se insertó nada.",
                        enabled=self.cfg.notifications,
                    )
                return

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
            "Listo. Config: %s | Motor: %s | Modelo: %s | Hilos CPU: %d | Tiempo real: %s | Inserción: %s",
            CONFIG_PATH,
            self.transcriber.backend,
            self.cfg.model,
            self.transcriber.cpu_threads,
            "sí" if self.cfg.realtime else "no",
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
            logger.info(
                "Modelo STT '%s' (%s, %d hilos) cargado en memoria.",
                self.cfg.model,
                self.transcriber.backend,
                self.transcriber.cpu_threads,
            )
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
        self._rt_stop.set()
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
