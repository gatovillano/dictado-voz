# -*- coding: utf-8 -*-
"""Motor STT local offline basado en faster-whisper."""

from __future__ import annotations

import threading
import wave
from pathlib import Path
from typing import Optional

import numpy as np


class TranscriberError(RuntimeError):
    """Error al cargar el modelo o transcribir audio."""


class LocalTranscriber:
    """Carga perezosa y thread-safe de WhisperModel (faster-whisper)."""

    def __init__(
        self,
        model_name: str = "base",
        device: str = "cpu",
        compute_type: str = "int8",
        language: str = "es",
    ) -> None:
        self.model_name = model_name
        self.device = device
        self.compute_type = compute_type
        self.language = language.strip() or None
        self._lock = threading.Lock()
        self._model = None

    def ensure_loaded(self) -> None:
        """Carga el modelo si aún no está en memoria."""
        with self._lock:
            if self._model is not None:
                return
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise TranscriberError(
                    "faster-whisper no está instalado. Ejecuta: pip install faster-whisper"
                ) from exc

            try:
                self._model = WhisperModel(
                    self.model_name,
                    device=self.device,
                    compute_type=self.compute_type,
                )
            except Exception as exc:
                raise TranscriberError(
                    f"No se pudo cargar el modelo '{self.model_name}' ({self.device}/{self.compute_type}): {exc}"
                ) from exc

    @staticmethod
    def _load_wav_float32(wav_path: Path) -> np.ndarray:
        """Lee un WAV PCM 16-bit mono a float32 [-1, 1] sin pasar por PyAV."""
        with wave.open(str(wav_path), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            frames = wf.readframes(wf.getnframes())

        if sampwidth != 2:
            raise TranscriberError(f"Formato WAV no soportado (sampwidth={sampwidth}).")

        audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
        if channels > 1:
            audio = audio.reshape(-1, channels).mean(axis=1)
        return audio

    def transcribe(self, wav_path: Path) -> str:
        """Transcribe un archivo WAV local y devuelve el texto limpio."""
        self.ensure_loaded()
        assert self._model is not None

        try:
            audio = self._load_wav_float32(wav_path)
            if audio.size == 0:
                return ""
            segments, _info = self._model.transcribe(
                audio,
                language=self.language,
                vad_filter=True,
                beam_size=5,
            )
            parts = [seg.text.strip() for seg in segments if seg.text and seg.text.strip()]
            return " ".join(parts).strip()
        except TranscriberError:
            raise
        except Exception as exc:
            raise TranscriberError(f"Fallo durante la transcripción: {exc}") from exc
