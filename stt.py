# -*- coding: utf-8 -*-
"""Motor STT local offline (onnx-asr / Parakeet TDT v3 y faster-whisper)."""

from __future__ import annotations

import os
import threading
import wave
from pathlib import Path
from typing import Optional

import numpy as np

# Alias cómodos para modelos ONNX (onnx-asr)
_ONNX_MODEL_ALIASES: dict[str, str] = {
    "parakeet": "nemo-parakeet-tdt-0.6b-v3",
    "parakeet-v3": "nemo-parakeet-tdt-0.6b-v3",
    "parakeet-tdt-0.6b-v3": "nemo-parakeet-tdt-0.6b-v3",
}

_PARAKEET_V3_REPO = "istupakov/parakeet-tdt-0.6b-v3-onnx"
_PARAKEET_V3_INT8_FILES = (
    "config.json",
    "vocab.txt",
    "encoder-model.int8.onnx",
    "decoder_joint-model.int8.onnx",
)
_SILERO_VAD_REPO = "istupakov/silero-vad-onnx"
_SILERO_VAD_FILES = ("config.json", "silero_vad.onnx")


class TranscriberError(RuntimeError):
    """Error al cargar el modelo o transcribir audio."""


def resolve_cpu_threads(cpu_threads: int = 0) -> int:
    """Devuelve el número de hilos de CPU efectivo (0 = núcleos físicos estimados)."""
    if cpu_threads and cpu_threads > 0:
        return int(cpu_threads)
    logical = os.cpu_count() or 4
    # En CPUs con SMT/Hyper-Threading, usar los núcleos físicos (~logical // 2)
    # evita contención en GEMM int8 tanto en ONNX Runtime como en CTranslate2.
    return max(1, min(8, logical // 2 if logical >= 4 else logical))


def _is_onnx_model(model_name: str) -> bool:
    low = (model_name or "").strip().lower()
    if low in _ONNX_MODEL_ALIASES:
        return True
    return low.startswith(("nemo-", "gigaam-", "onnx:", "vosk", "t-tech/"))


def _resolve_onnx_model_name(model_name: str) -> str:
    raw = (model_name or "").strip()
    low = raw.lower()
    if low in _ONNX_MODEL_ALIASES:
        return _ONNX_MODEL_ALIASES[low]
    if low.startswith("onnx:"):
        return raw[5:].strip()
    return raw


def _tokens_to_words(
    tokens: list[str],
    starts: list[float],
    ends: Optional[list[float]],
    offset_s: float = 0.0,
) -> list[tuple[float, float, str]]:
    """
    Agrupa subword tokens de SentencePiece (donde el inicio de palabra comienza
    con espacio ' ') en palabras con timestamps absolutos (inicio_s, fin_s, palabra).
    """
    if not tokens or not starts:
        return []

    end_list = ends if (ends and len(ends) == len(starts)) else starts
    words: list[tuple[float, float, str]] = []
    cur_text = ""
    cur_start = 0.0
    cur_end = 0.0

    for tok, st, en in zip(tokens, starts, end_list):
        if not tok:
            continue
        t_start = float(st) + offset_s
        t_end = max(t_start, float(en) + offset_s)

        if tok.startswith(" ") and cur_text:
            clean = cur_text.strip()
            if clean:
                words.append((cur_start, cur_end, clean))
            cur_text = tok.lstrip(" ")
            cur_start = t_start
            cur_end = t_end
        else:
            if not cur_text:
                cur_start = t_start
                cur_text = tok.lstrip(" ")
            else:
                cur_text += tok
            cur_end = t_end

    clean = cur_text.strip()
    if clean:
        words.append((cur_start, cur_end, clean))
    return words


class LocalTranscriber:
    """
    Carga perezosa y thread-safe del motor STT local.
    Soporta:
      - onnx-asr (ej. 'nemo-parakeet-tdt-0.6b-v3', alias 'parakeet-v3')
      - faster-whisper (ej. 'tiny', 'base', 'small', 'medium', 'large-v3')
    """

    def __init__(
        self,
        model_name: str = "nemo-parakeet-tdt-0.6b-v3",
        device: str = "cpu",
        compute_type: str = "int8",
        language: str = "es",
        cpu_threads: int = 0,
    ) -> None:
        self.model_name = model_name
        self.device = device
        self.compute_type = compute_type
        self.language = language.strip() or None
        self.cpu_threads = resolve_cpu_threads(cpu_threads)
        self.backend = "onnx-asr" if _is_onnx_model(model_name) else "faster-whisper"

        self._lock = threading.Lock()
        self._infer_lock = threading.Lock()
        self._model = None
        self._vad = None

    def ensure_loaded(self) -> None:
        """Carga el modelo en memoria si aún no está cargado."""
        with self._lock:
            if self._model is not None:
                return
            if self.backend == "onnx-asr":
                self._load_onnx_asr()
            else:
                self._load_faster_whisper()

    def _load_onnx_asr(self) -> None:
        try:
            import onnx_asr
            import onnxruntime as ort
        except ImportError as exc:
            raise TranscriberError(
                "onnx-asr u onnxruntime no está instalado. Ejecuta: pip install onnx-asr onnxruntime"
            ) from exc

        resolved = _resolve_onnx_model_name(self.model_name)
        quant = "int8" if (self.compute_type or "").lower() == "int8" else None

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = self.cpu_threads
        opts.inter_op_num_threads = 1

        providers = (
            ["CUDAExecutionProvider", "CPUExecutionProvider"]
            if (self.device or "").lower() == "cuda"
            else ["CPUExecutionProvider"]
        )

        def _do_load():
            model = onnx_asr.load_model(
                resolved,
                quantization=quant,
                sess_options=opts,
                providers=providers,
            )
            vad = onnx_asr.load_vad("silero-vad", providers=["CPUExecutionProvider"])
            return model, vad

        try:
            self._model, self._vad = _do_load()
        except Exception as first_exc:
            # Si Hugging Face devuelve 429 en el endpoint /tree (snapshot_download),
            # descargamos los archivos exactos directamente por /resolve y reintentamos.
            if resolved == "nemo-parakeet-tdt-0.6b-v3" and quant == "int8":
                try:
                    from huggingface_hub import hf_hub_download

                    for fname in _PARAKEET_V3_INT8_FILES:
                        hf_hub_download(_PARAKEET_V3_REPO, fname)
                    for fname in _SILERO_VAD_FILES:
                        hf_hub_download(_SILERO_VAD_REPO, fname)
                    self._model, self._vad = _do_load()
                    return
                except Exception:
                    pass
            raise TranscriberError(
                f"No se pudo cargar el modelo ONNX '{self.model_name}' "
                f"({self.device}/{self.compute_type}): {first_exc}"
            ) from first_exc

    def _load_faster_whisper(self) -> None:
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
                cpu_threads=self.cpu_threads,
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

    @classmethod
    def load_wav_float32(cls, wav_path: Path) -> np.ndarray:
        """API pública para leer un WAV 16-bit mono como float32."""
        try:
            return cls._load_wav_float32(wav_path)
        except TranscriberError:
            raise
        except Exception as exc:
            raise TranscriberError(f"No se pudo leer el audio WAV: {exc}") from exc

    def _run_onnx_words(
        self,
        audio: np.ndarray,
        sample_rate: int = 16000,
    ) -> list[tuple[float, float, str]]:
        """Ejecuta Parakeet/ONNX-ASR con Silero VAD y devuelve palabras (inicio_s, fin_s, palabra)."""
        self.ensure_loaded()
        assert self._model is not None

        if audio.size == 0:
            return []

        audio_f32 = np.ascontiguousarray(audio, dtype=np.float32)
        with self._infer_lock:
            try:
                if self._vad is not None:
                    adapter = self._model.with_vad(
                        self._vad,
                        min_silence_duration_ms=300,
                        speech_pad_ms=150,
                    ).with_timestamps()
                    segments = list(adapter.recognize(audio_f32, sample_rate=sample_rate))
                    words: list[tuple[float, float, str]] = []
                    for seg in segments:
                        if seg.tokens and seg.timestamps:
                            words.extend(
                                _tokens_to_words(
                                    seg.tokens,
                                    seg.timestamps,
                                    seg.end_timestamps,
                                    offset_s=float(seg.start),
                                )
                            )
                        elif seg.text and seg.text.strip():
                            words.append((float(seg.start), float(seg.end), seg.text.strip()))
                    return words

                res = self._model.with_timestamps().recognize(audio_f32, sample_rate=sample_rate)
                if res.tokens and res.timestamps:
                    return _tokens_to_words(res.tokens, res.timestamps, res.end_timestamps, offset_s=0.0)
                if res.text and res.text.strip():
                    dur = len(audio_f32) / float(sample_rate)
                    return [(0.0, dur, res.text.strip())]
                return []
            except Exception as exc:
                raise TranscriberError(f"Fallo durante la transcripción ONNX: {exc}") from exc

    def _run_whisper_words(
        self,
        audio: np.ndarray,
        *,
        initial_prompt: Optional[str],
        beam_size: int,
        condition_on_previous_text: bool,
    ) -> list[tuple[float, float, str]]:
        """Ejecuta faster-whisper con word_timestamps y devuelve (inicio_s, fin_s, palabra)."""
        self.ensure_loaded()
        assert self._model is not None

        if audio.size == 0:
            return []

        with self._infer_lock:
            try:
                segments, _info = self._model.transcribe(
                    audio,
                    language=self.language,
                    vad_filter=True,
                    beam_size=beam_size,
                    word_timestamps=True,
                    initial_prompt=initial_prompt or None,
                    condition_on_previous_text=condition_on_previous_text,
                )
                words: list[tuple[float, float, str]] = []
                for seg in segments:
                    if seg.words:
                        for w in seg.words:
                            txt = (w.word or "").strip()
                            if txt:
                                words.append((float(w.start), float(w.end), txt))
                    else:
                        txt = (seg.text or "").strip()
                        if txt:
                            words.append((float(seg.start), float(seg.end), txt))
                return words
            except Exception as exc:
                raise TranscriberError(f"Fallo durante la transcripción: {exc}") from exc

    def transcribe(self, wav_path: Path, sample_rate: int = 16000) -> str:
        """Transcribe un archivo WAV local completo y devuelve el texto limpio."""
        audio = self.load_wav_float32(wav_path)
        if self.backend == "onnx-asr":
            self.ensure_loaded()
            assert self._model is not None
            if audio.size == 0:
                return ""
            audio_f32 = np.ascontiguousarray(audio, dtype=np.float32)
            with self._infer_lock:
                try:
                    if self._vad is not None:
                        segments = list(
                            self._model.with_vad(
                                self._vad,
                                min_silence_duration_ms=300,
                                speech_pad_ms=150,
                            ).recognize(audio_f32, sample_rate=sample_rate)
                        )
                        return " ".join(
                            (seg.text or "").strip() for seg in segments if (seg.text or "").strip()
                        ).strip()
                    return str(self._model.recognize(audio_f32, sample_rate=sample_rate)).strip()
                except Exception as exc:
                    raise TranscriberError(f"Fallo durante la transcripción ONNX: {exc}") from exc

        words = self._run_whisper_words(
            audio,
            initial_prompt=None,
            beam_size=5,
            condition_on_previous_text=True,
        )
        return " ".join(w for _, _, w in words).strip()

    def transcribe_words(
        self,
        audio: np.ndarray,
        *,
        sample_rate: int = 16000,
        initial_prompt: Optional[str] = None,
        beam_size: int = 2,
    ) -> list[tuple[float, float, str]]:
        """
        Transcribe un bloque de audio y devuelve palabras con timestamps
        (inicio_s, fin_s, palabra) relativos al inicio del array `audio`.
        """
        if self.backend == "onnx-asr":
            return self._run_onnx_words(audio, sample_rate=sample_rate)

        return self._run_whisper_words(
            audio,
            initial_prompt=initial_prompt,
            beam_size=beam_size,
            condition_on_previous_text=False,
        )

    def transcribe_chunk(
        self,
        audio: np.ndarray,
        initial_prompt: Optional[str] = None,
        beam_size: int = 1,
    ) -> list[tuple[float, float, str]]:
        """Compatibilidad: delega a transcribe_words()."""
        return self.transcribe_words(
            audio,
            initial_prompt=initial_prompt,
            beam_size=beam_size,
        )
