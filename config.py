# -*- coding: utf-8 -*-
"""Configuración de dictado-voz (archivo JSON en ~/.config/dictado-voz/config.json)."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "dictado-voz"
CONFIG_PATH = CONFIG_DIR / "config.json"


@dataclass
class AppConfig:
    # Atajo global (ej. "Ctrl+Alt+D", "Super+Shift+D", "F9")
    hotkey: str = "Ctrl+Alt+D"
    # Modelo STT:
    #   - ONNX (recomendado en CPU): "nemo-parakeet-tdt-0.6b-v3" (alias "parakeet-v3")
    #   - faster-whisper: "tiny", "base", "small", "medium", "large-v3"
    model: str = "nemo-parakeet-tdt-0.6b-v3"
    # Dispositivo de inferencia: cpu, cuda
    device: str = "cpu"
    # Tipo de cómputo / cuantización: int8, float16, float32
    compute_type: str = "int8"
    # Hilos de CPU para inferencia (0 = automático según núcleos físicos)
    cpu_threads: int = 0
    # Idioma por defecto (ISO 639-1, ej. "es", "en", o "" para autodetección; Parakeet v3 autodetecta)
    language: str = "es"
    # Método de inserción: auto, wtype, ydotool, clipboard
    insert_method: str = "auto"
    # Restaurar portapapeles tras usar el fallback wl-copy + Ctrl+V
    restore_clipboard: bool = True
    # Frecuencia de muestreo para captura (16000 Hz nativa para Parakeet/Whisper)
    sample_rate: int = 16000
    # Dispositivo de entrada de audio ("" = micrófono por defecto)
    audio_device: str = ""
    # Mostrar notificaciones de escritorio
    notifications: bool = True
    # Transcripción en tiempo real (inserta palabras estables mientras hablas)
    realtime: bool = True
    # Cada cuántos segundos revisar el audio nuevo en busca de palabras estables
    realtime_interval: float = 0.8
    # Margen de seguridad (s) antes de confirmar una palabra (evita cortar palabras)
    realtime_commit_delay: float = 0.8
    # Ventana máxima (s) antes de deslizar el contexto de audio hacia adelante
    realtime_max_chunk: float = 15.0


def load_config(path: Path = CONFIG_PATH) -> AppConfig:
    """Carga la configuración desde JSON; si no existe, crea una plantilla por defecto."""
    cfg = AppConfig()
    if not path.exists():
        try:
            save_config(cfg, path)
        except OSError:
            pass
        return cfg

    try:
        with path.open("r", encoding="utf-8") as fh:
            raw: dict[str, Any] = json.load(fh)
        if isinstance(raw, dict):
            valid_fields = {f for f in asdict(cfg)}
            for key, value in raw.items():
                if key in valid_fields and value is not None:
                    setattr(cfg, key, value)
    except (OSError, json.JSONDecodeError):
        pass
    return cfg


def save_config(cfg: AppConfig, path: Path = CONFIG_PATH) -> None:
    """Guarda la configuración actual en disco."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(asdict(cfg), fh, indent=2, ensure_ascii=False)
        fh.write("\n")
