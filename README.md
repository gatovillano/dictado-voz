# Dictado por Voz (Wayland / Noctalia)

Aplicación ligera y **100% local/offline** de dictado por voz (*speech-to-text*) para Linux con Wayland (probada para integrarse con **Noctalia Shell** y compositores como Hyprland/Sway).

Permite iniciar y detener la grabación desde un icono en la bandeja del sistema o mediante un atajo de teclado global (`Ctrl+Alt+D` por defecto), transcribir localmente con `faster-whisper` e insertar el texto directamente en la posición actual del cursor.

---

## Características

- **Bandeja del sistema nativa (StatusNotifierItem + DBusMenu)**:
  - Estados visibles: **Inactivo** (azul), **Grabando** (rojo) y **Transcribiendo** (ámbar).
  - Clic izquierdo: alterna iniciar / detener dictado.
  - Menú contextual: `Iniciar dictado` / `Detener dictado` y `Salir`.
  - **Fallback automático**: si el entorno no tiene `StatusNotifierWatcher`, abre una mini ventana flotante GTK3.
- **Atajo global sin root**:
  - Intenta usar `org.freedesktop.portal.GlobalShortcuts` si la app está registrada vía `.desktop`.
  - Fallback automático a lectura pasiva de `/dev/input/event*` (requiere pertenecer al grupo `input`).
- **STT 100% local**: soporta **NVIDIA Parakeet TDT 0.6B v3** (`onnx-asr`, INT8 ONNX — por defecto, muy rápido y preciso en CPU para español y 24 idiomas europeos más) y **`faster-whisper`** (`tiny`, `base`, `small`, `medium`, `large-v3`).
- **Modo tiempo real**: con `"realtime": true` (activo por defecto) analiza la ventana de audio con timestamps por palabra, contexto acústico deslizante y acuerdo local (*LocalAgreement-2*) para insertar palabras solo cuando son estables, evitando cortes y duplicados. Al detener, completa la cola final con contexto previo.
- **Inserción robusta en Wayland**:
  1. `wtype` (protocolo `virtual-keyboard` de Wayland, escribe directo sin tocar el portapapeles).
  2. `ydotool` (vía `ydotoold`, útil en apps XWayland o que ignoran `virtual-keyboard`).
  3. Fallback: `wl-copy` + simulación de `Ctrl+V` (restaura el portapapeles previo si `wl-paste` está disponible).

---

## Dependencias del sistema

En Ubuntu / Debian / Arch / Fedora necesitas:

- **Python 3.10+** con bindings GTK/D-Bus del sistema (`python3-gi`, `python3-dbus`, `python3-pil`) o compilación en venv.
- **Audio**: `pipewire-utils` (`pw-record`, recomendado) o `pulseaudio-utils` (`parecord`) o `alsa-utils` (`arecord`).
- **Inserción de texto en Wayland**:
  - `wtype` (recomendado, escritura directa).
  - Opcional: `ydotool` (con `ydotoold` corriendo como usuario).
  - Fallback: `wl-clipboard` (`wl-copy` / `wl-paste`).
- **Notificaciones**: `libnotify-bin` (`notify-send`).

Ejemplo en Ubuntu/Debian:
```bash
sudo apt update
sudo apt install -y python3-venv python3-gi python3-dbus python3-pil \
  pipewire-utils wtype wl-clipboard libnotify-bin
```

Ejemplo en Arch Linux:
```bash
sudo pacman -S python python-gobject python-dbus python-pillow \
  pipewire wtype wl-clipboard libnotify
```

---

## Instalación paso a paso

1. Entra al directorio del proyecto:
   ```bash
   cd /home/gato/Proyectos/dictado-voz
   ```

2. Crea un entorno virtual heredando los paquetes GTK/D-Bus del sistema (`--system-site-packages` evita compilar PyGObject/dbus-python):
   ```bash
   python3 -m venv --system-site-packages .venv
   source .venv/bin/activate
   pip install --upgrade pip
   pip install faster-whisper Pillow
   ```
   *(Si prefieres instalar todo dentro del venv sin `--system-site-packages`, usa `pip install -r requirements.txt`, teniendo `libgirepository1.0-dev` y `libdbus-1-dev` instalados).*

3. *(Para el atajo global sin root vía `evdev`)* Verifica que tu usuario pertenece al grupo `input`:
   ```bash
   groups | grep -q '\binput\b' || sudo usermod -aG input "$USER"
   ```
   *(Si acabas de añadirte al grupo `input`, cierra sesión y vuelve a entrar para que aplique).*

---

## Cómo ejecutar

```bash
cd /home/gato/Proyectos/dictado-voz
./.venv/bin/python app.py
```

Al iniciar por primera vez:
- Se creará `~/.config/dictado-voz/config.json` con los valores por defecto.
- El modelo `base` de `faster-whisper` (~145 MB) se descargará automáticamente en caché local (`~/.cache/huggingface/`) la primera vez que se cargue.

---

## Configuración

Edita `~/.config/dictado-voz/config.json`:

```json
{
  "hotkey": "Ctrl+Alt+D",
  "model": "nemo-parakeet-tdt-0.6b-v3",
  "device": "cpu",
  "compute_type": "int8",
  "cpu_threads": 0,
  "language": "es",
  "insert_method": "auto",
  "restore_clipboard": true,
  "sample_rate": 16000,
  "audio_device": "",
  "notifications": true,
  "realtime": true,
  "realtime_interval": 0.8,
  "realtime_commit_delay": 0.8,
  "realtime_max_chunk": 15.0
}
```

Opciones principales:
- `hotkey`: combinación global, p. ej. `"Ctrl+Alt+D"`, `"Super+Shift+D"`, `"F9"`.
- `model`: `"nemo-parakeet-tdt-0.6b-v3"` (alias `"parakeet-v3"`, recomendado en CPU por velocidad y precisión en español), o modelos `faster-whisper` (`"tiny"`, `"base"`, `"small"`, `"medium"`, `"large-v3"`).
- `cpu_threads`: hilos de CPU para inferencia (`0` = automático según núcleos físicos).
- `language`: `"es"` por defecto para Whisper (`""` para autodetección); Parakeet v3 autodetecta el idioma automáticamente.
- `insert_method`:
  - `"auto"` (recomendado): intenta `wtype` → `ydotool` → `wl-copy + Ctrl+V`.
  - `"wtype"`, `"ydotool"` o `"clipboard"` para forzar uno específico.
- `restore_clipboard`: si es `true`, restaura el contenido previo del portapapeles tras usar el fallback `wl-copy + Ctrl+V`.
- `realtime`: `true` por defecto. Pon `false` si prefieres transcribir todo al detener.
- `realtime_interval`: cada cuántos segundos revisar el audio nuevo (por defecto `0.8`).
- `realtime_commit_delay`: margen en segundos antes de confirmar una palabra estable (por defecto `0.8`).
- `realtime_max_chunk`: ventana máxima en segundos antes de deslizar el contexto de audio hacia adelante (por defecto `15.0`).

---

## Autoinicio opcional (systemd --user o .desktop)

### Opción A: Servicio `systemd --user`
```bash
mkdir -p ~/.config/systemd/user
cp /home/gato/Proyectos/dictado-voz/service/dictado-voz.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now dictado-voz.service
```

### Opción B: Entrada `.desktop` (autostart / lanzador)
```bash
mkdir -p ~/.config/autostart ~/.local/share/applications
cp /home/gato/Proyectos/dictado-voz/service/dictado-voz.desktop ~/.config/autostart/
cp /home/gato/Proyectos/dictado-voz/service/dictado-voz.desktop ~/.local/share/applications/
```
*(Instalar el `.desktop` en `~/.local/share/applications/` también permite que el portal `GlobalShortcuts` reconozca el `app_id` si tu compositor lo soporta).*

---

## Limitaciones conocidas en Wayland / Noctalia

1. **Atajos globales en Wayland**: Wayland bloquea por diseño que una app capture teclas globales de otras ventanas. Por ello se usa `org.freedesktop.portal.GlobalShortcuts` (cuando hay `.desktop` registrado) y como fallback lectura pasiva de `/dev/input/event*` (requiere grupo `input`). Si no deseas usar el grupo `input`, puedes mapear un atajo nativo en tu compositor (ej. Hyprland) que envíe `SIGUSR1` o ejecute un toggle, o usar el clic en el tray.
2. **Apps XWayland o Electron antiguas**: `wtype` usa el protocolo Wayland `virtual-keyboard`; algunas apps XWayland pueden ignorar caracteres acentuados o eventos de `wtype`. En ese caso configura `"insert_method": "ydotool"` (con `ydotoold` activo) o `"clipboard"`.
3. **Fallback de portapapeles**: si se usa `wl-copy + Ctrl+V`, el portapapeles se sobrescribe brevemente durante ~250 ms antes de restaurarse (si `wl-paste` está instalado).
4. **Primer arranque**: la descarga inicial del modelo `faster-whisper` requiere conexión a internet una sola vez; después funciona 100% offline.
5. **Tiempo real**: `faster-whisper` no es un motor de streaming nativo; el dictado en vivo re-transcribe el audio pendiente con solapamiento de contexto y confirma solo segmentos estables. Aun así puede ser menos preciso que el modo por lotes (`realtime: false`), sobre todo en CPU o con frases largas sin pausas. Si notas errores, usa el modo por lotes o sube `realtime_commit_delay`.
