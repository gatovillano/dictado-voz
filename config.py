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
    # Modelo de faster-whisper: tiny, base, small, medium, large-v3
    model: str = "base"
    # Dispositivo de inferencia: auto, cpu, cuda
    device: str = "cpu"
    # Tipo de cómputo: int8, float16, float32
    compute_type: str = "int8"
    # Idioma por defecto (código ISO 639-1, ej. "es", "en", o "" para autodetección)
    language: str = "es"
    # Método de inserción: auto, wtype, ydotool, clipboard
    insert_method: str = "auto"
    # Restaurar portapapeles tras usar el fallback wl-copy + Ctrl+V
    restore_clipboard: bool = True
    # Frecuencia de muestreo para captura (16000 Hz es nativa para Whisper)
    sample_rate: int = 16000
    # Dispositivo de entrada de audio (None / "" = micrófono por defecto)
    audio_device: str = ""
    # Mostrar notificaciones de escritorio
    notifications: bool = True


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
