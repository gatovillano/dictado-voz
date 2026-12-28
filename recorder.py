# -*- coding: utf-8 -*-
"""Grabador de audio local no bloqueante (PipeWire / PulseAudio / ALSA / sounddevice)."""

from __future__ import annotations

import os
import shutil
import signal
import struct
import subprocess
import tempfile
import threading
import wave
from pathlib import Path
from typing import Optional

import numpy as np


class RecorderError(RuntimeError):
    """Error al iniciar o finalizar la captura de audio."""


class AudioRecorder:
    """
    Captura audio mono a 16 kHz (s16le WAV) usando herramientas nativas de Linux
    (pw-record -> parecord -> arecord) o sounddevice como respaldo.
    """

    def __init__(self, sample_rate: int = 16000, device: str = "") -> None:
        self.sample_rate = sample_rate
        self.device = device.strip()
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._wav_path: Optional[Path] = None
        self._recording = False

        # Respaldo con sounddevice si no hay CLI de audio
        self._sd_stream = None
        self._sd_frames: list = []

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._recording

    def _pick_backend(self) -> str:
        if shutil.which("pw-record"):
            return "pw-record"
        if shutil.which("parecord"):
            return "parecord"
        if shutil.which("arecord"):
            return "arecord"
        try:
            import sounddevice  # noqa: F401
            return "sounddevice"
        except ImportError:
            raise RecorderError(
                "No hay backend de grabación disponible. "
                "Instala pipewire-utils (pw-record) o pulseaudio-utils (parecord)."
            )

    def start(self) -> Path:
        """Inicia la grabación en un archivo WAV temporal y retorna su ruta."""
        with self._lock:
            if self._recording:
                assert self._wav_path is not None
                return self._wav_path

            backend = self._pick_backend()
            fd, tmp_name = tempfile.mkstemp(prefix="dictado_", suffix=".wav")
            os.close(fd)
            wav_path = Path(tmp_name)

            try:
                if backend == "pw-record":
                    cmd = [
                        "pw-record",
                        "--rate",
                        str(self.sample_rate),
                        "--channels",
                        "1",
                        "--format",
                        "s16",
                    ]
                    if self.device:
                        cmd.extend(["--target", self.device])
                    cmd.append(str(wav_path))
                    self._start_subprocess(cmd)

                elif backend == "parecord":
                    cmd = [
                        "parecord",
                        "--file-format=wav",
                        f"--rate={self.sample_rate}",
                        "--channels=1",
                        "--format=s16le",
                    ]
                    if self.device:
                        cmd.extend(["--device", self.device])
                    cmd.append(str(wav_path))
                    self._start_subprocess(cmd)

                elif backend == "arecord":
                    cmd = [
                        "arecord",
                        "-f",
                        "S16_LE",
                        "-r",
                        str(self.sample_rate),
                        "-c",
                        "1",
                        "-t",
                        "wav",
                    ]
                    if self.device:
                        cmd.extend(["-D", self.device])
                    cmd.append(str(wav_path))
                    self._start_subprocess(cmd)

                else:
                    self._start_sounddevice()

                self._wav_path = wav_path
                self._recording = True
                return wav_path

            except Exception as exc:
                self._cleanup_file(wav_path)
                self._proc = None
                self._sd_stream = None
                self._recording = False
                raise RecorderError(f"No se pudo iniciar el micrófono ({backend}): {exc}") from exc

    def _start_subprocess(self, cmd: list[str]) -> None:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        # Comprobación breve para detectar fallo inmediato (ej. sin micrófono)
        try:
            rc = proc.wait(timeout=0.15)
            err = (proc.stderr.read() if proc.stderr else b"").decode("utf-8", "replace").strip()
            raise RecorderError(err or f"el proceso terminó inmediatamente (código {rc})")
        except subprocess.TimeoutExpired:
            pass
        self._proc = proc

    def _start_sounddevice(self) -> None:
        import sounddevice as sd

        self._sd_frames = []

        def callback(indata, frames, time_info, status):
            self._sd_frames.append(indata.copy())

        stream = sd.InputStream(
            samplerate=self.sample_rate,
            channels=1,
            dtype="int16",
            device=self.device or None,
            callback=callback,
        )
        stream.start()
        self._sd_stream = stream

    def snapshot_audio(self) -> np.ndarray:
        """
        Devuelve una copia float32 [-1, 1] del audio capturado hasta ahora,
        sin detener la grabación. Seguro para leer mientras el backend escribe.
        """
        with self._lock:
            sd_process = self._proc is None and self._sd_stream is not None
            frames = list(self._sd_frames) if sd_process else None
            wav_path = self._wav_path

        if frames is not None:
            if not frames:
                return np.zeros(0, dtype=np.float32)
            audio = np.concatenate(frames, axis=0).reshape(-1)
            return audio.astype(np.float32) / 32768.0

        if wav_path is not None:
            return self._read_wav_data_so_far(wav_path)

        return np.zeros(0, dtype=np.float32)

    @staticmethod
    def _read_wav_data_so_far(wav_path: Path) -> np.ndarray:
        """
        Lee el chunk 'data' de un WAV que puede estar escribiéndose todavía.
        Tolera cabeceras con tamaño de datos 0 / 0xFFFFFFFF / incompleto.
        """
        try:
            data = wav_path.read_bytes()
        except OSError:
            return np.zeros(0, dtype=np.float32)

        if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
            return np.zeros(0, dtype=np.float32)

        pos = 12
        pcm = b""
        while pos + 8 <= len(data):
            chunk_id = data[pos : pos + 4]
            chunk_size = struct.unpack_from("<I", data, pos + 4)[0]
            body = pos + 8
            if chunk_id == b"data":
                if chunk_size == 0 or chunk_size == 0xFFFFFFFF or body + chunk_size > len(data):
                    end = len(data)
                else:
                    end = body + chunk_size
                pcm = data[body:end]
                break
            # Los chunks WAV se alinean a 2 bytes
            pos = body + chunk_size + (chunk_size & 1)

        if not pcm:
            return np.zeros(0, dtype=np.float32)

        pcm = pcm[: len(pcm) - (len(pcm) % 2)]
        return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0

    def stop(self) -> Path:
        """Detiene la grabación, cierra recursos de audio y retorna la ruta del WAV."""
        with self._lock:
            if not self._recording or self._wav_path is None:
                raise RecorderError("No hay ninguna grabación activa.")

            wav_path = self._wav_path
            proc = self._proc
            sd_stream = self._sd_stream
            self._proc = None
            self._sd_stream = None
            self._recording = False

        try:
            if proc is not None:
                if proc.poll() is None:
                    proc.send_signal(signal.SIGINT)
                    try:
                        proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        proc.terminate()
                        try:
                            proc.wait(timeout=1.5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=1.0)
                if proc.stderr:
                    proc.stderr.close()

            elif sd_stream is not None:
                import numpy as np

                sd_stream.stop()
                sd_stream.close()
                audio = (
                    np.concatenate(self._sd_frames, axis=0)
                    if self._sd_frames
                    else np.zeros((0, 1), dtype=np.int16)
                )
                self._sd_frames = []
                with wave.open(str(wav_path), "wb") as wf:
                    wf.setnchannels(1)
                    wf.setsampwidth(2)
                    wf.setframerate(self.sample_rate)
                    wf.writeframes(audio.tobytes())

            if not wav_path.exists() or wav_path.stat().st_size <= 44:
                raise RecorderError("No se capturó audio del micrófono (archivo vacío).")

            return wav_path

        except Exception:
            self._cleanup_file(wav_path)
            raise

    def abort(self) -> None:
        """Cancela cualquier grabación en curso y limpia archivos temporales."""
        with self._lock:
            proc = self._proc
            sd_stream = self._sd_stream
            wav_path = self._wav_path
            self._proc = None
            self._sd_stream = None
            self._wav_path = None
            self._recording = False

        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            if proc.stderr:
                try:
                    proc.stderr.close()
                except Exception:
                    pass

        if sd_stream is not None:
            try:
                sd_stream.stop()
                sd_stream.close()
            except Exception:
                pass
            self._sd_frames = []

        if wav_path is not None:
            self._cleanup_file(wav_path)

    @staticmethod
    def _cleanup_file(path: Path) -> None:
        try:
            if path.exists():
                path.unlink()
        except OSError:
            pass
