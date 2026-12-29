#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Кастомный Discord Rich Presence: GUI в стиле Discord поверх официального локального RPC."""

from __future__ import annotations

import copy
import json
import os
import queue
import re
import sys
import threading
import time
import tkinter as tk
import webbrowser
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk
from urllib.parse import urlparse

try:
    import pypresence.baseclient as _pypresence_baseclient
    import pypresence.utils as _pypresence_utils
    from pypresence import Presence
    from pypresence.exceptions import (
        ConnectionTimeout,
        DiscordError,
        DiscordNotFound,
        InvalidArgument,
        InvalidID,
        InvalidPipe,
        PipeClosed,
        ResponseTimeout,
        ServerError,
    )
    from pypresence.types import ActivityType, StatusDisplayType
except ImportError as exc:  # pragma: no cover - защита от запуска без зависимостей
    _err = exc
    try:
        _root = tk.Tk()
        _root.withdraw()
        messagebox.showerror(
            "Не хватает библиотеки pypresence",
            "Не удалось импортировать pypresence.\n\n"
            "Установите зависимости командой:\n"
            "    python -m pip install -r requirements.txt\n\n"
            f"Технические детали: {_err}",
        )
    except Exception:
        pass
    sys.exit(1)

# Трей — необязательная часть: если pystray/Pillow не установлены, программа
# продолжает работать, а закрытие окна завершает её как обычно.
try:
    import pystray
    from PIL import Image as PILImage
except Exception:  # pragma: no cover - зависит от окружения
    pystray = None  # type: ignore[assignment]
    PILImage = None  # type: ignore[assignment]

TRAY_AVAILABLE = pystray is not None and PILImage is not None

try:
    import winreg
except ImportError:  # pragma: no cover - не Windows
    winreg = None  # type: ignore[assignment]


# Каталог программы: рядом с .py или рядом с .exe (там хранится config.json).
if getattr(sys, "frozen", False):
    BASE_DIR = Path(sys.executable).resolve().parent
else:
    BASE_DIR = Path(__file__).resolve().parent
# Ресурсы (иконки) в exe-сборке PyInstaller распаковывает во временную папку.
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR))
CONFIG_PATH = BASE_DIR / "config.json"
ICON_PNG = RESOURCE_DIR / "icon.png"
ICON_ICO = RESOURCE_DIR / "icon.ico"
DEV_PORTAL_URL = "https://discord.com/developers/applications"

# Автозапуск Windows: запись в HKCU\...\Run с флагом --autostart.
AUTOSTART_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "DiscordRichPresence"
AUTOSTART_FLAG = "--autostart"
AUTOSTART_SUPPORTED = winreg is not None and sys.platform == "win32"


def autostart_command() -> str:
    """Команда, которая прописывается в автозапуск Windows."""
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" {AUTOSTART_FLAG}'
    script = Path(__file__).resolve()
    python = Path(sys.executable).resolve()
    pythonw = python.with_name("pythonw.exe")
    exe = pythonw if pythonw.exists() else python
    return f'"{exe}" "{script}" {AUTOSTART_FLAG}'


def autostart_registered() -> bool:
    """Есть ли запись автозапуска в реестре текущего пользователя."""
    if winreg is None or sys.platform != "win32":
        return False
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, winreg.KEY_READ
        ) as key:
            winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
        return True
    except OSError:
        return False


def set_autostart(enabled: bool) -> None:
    """Добавляет или удаляет запись автозапуска. При ошибке реестра бросает OSError."""
    if winreg is None or sys.platform != "win32":
        raise OSError("Автозапуск Windows поддерживается только на Windows.")
    if enabled:
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.SetValueEx(
                key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, autostart_command()
            )
        return
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, AUTOSTART_REG_PATH, 0, winreg.KEY_SET_VALUE
        ) as key:
            winreg.DeleteValue(key, AUTOSTART_VALUE_NAME)
    except FileNotFoundError:
        pass

# Палитра в стиле Discord (тёмная тема).
C_BG = "#313338"
C_PANEL = "#2b2d31"
C_HEADER = "#1e1f22"
C_INPUT = "#1e1f22"
C_INPUT_TEXT = "#f2f3f5"
C_BORDER = "#3f4147"
C_TEXT = "#f2f3f5"
C_MUTED = "#b5bac1"
C_DIM = "#949ba4"
C_BLURPLE = "#5865f2"
C_BLURPLE_HOVER = "#4752c4"
C_BLURPLE_PRESSED = "#3c45a5"
C_BUTTON = "#4e5058"
C_BUTTON_HOVER = "#6d6f78"
C_GREEN = "#23a55a"
C_YELLOW = "#f0b232"
C_RED = "#f23f43"
C_LINK = "#00a8fc"

# Интервалы автопереподключения (мс): обычная проверка и повтор при потере связи.
HEARTBEAT_OK_MS = 20_000
HEARTBEAT_RETRY_MS = 5_000


# --------------------------------------------------------------------------- #
#                         Поиск локального IPC-канала Discord                  #
# --------------------------------------------------------------------------- #
# В pypresence 4.6.x поиск pipe на Windows использует os.path.exists() для
# именованных каналов. На Windows это может вернуть False для рабочего канала
# (WinError 231 «все копии канала заняты»), и библиотека ошибочно решает, что
# Discord не запущен. Поэтому ищем каналы сами и перебираем их при подключении.

_ORIGINAL_GET_IPC_PATH = _pypresence_baseclient.get_ipc_path
_PIPE_PREFIXES = ("\\\\?\\pipe\\", "\\\\.\\pipe\\")


def discover_ipc_paths() -> list[str]:
    """Возвращает существующие каналы discord-ipc-* (только Windows)."""
    if sys.platform != "win32":
        return []
    found: list[str] = []
    try:
        with os.scandir(r"\\?\pipe") as entries:
            for entry in entries:
                if entry.name.startswith("discord-ipc-"):
                    found.append(entry.path)
    except OSError:
        return []

    def sort_key(path: str) -> tuple[int, int | str]:
        suffix = path.rsplit("discord-ipc-", 1)[-1]
        return (0, int(suffix)) if suffix.isdigit() else (1, suffix)

    return sorted(set(found), key=sort_key)


def _get_ipc_path_compat(pipe: object = None) -> str | None:
    """Замена pypresence.get_ipc_path: понимает и номер pipe, и полный путь."""
    if sys.platform == "win32":
        if pipe is not None:
            pipe_s = str(pipe)
            if pipe_s.startswith(_PIPE_PREFIXES):
                return pipe_s
        prefix = "discord-ipc-" if pipe is None else f"discord-ipc-{pipe}"
        for path in discover_ipc_paths():
            if os.path.basename(path).startswith(prefix):
                return path
        return None
    return _ORIGINAL_GET_IPC_PATH(pipe)  # type: ignore[arg-type]


_pypresence_baseclient.get_ipc_path = _get_ipc_path_compat
_pypresence_utils.get_ipc_path = _get_ipc_path_compat

ACTIVITY_TYPES: list[tuple[str, ActivityType]] = [
    ("Играет (Playing)", ActivityType.PLAYING),
    ("Смотрит (Watching)", ActivityType.WATCHING),
    ("Слушает (Listening)", ActivityType.LISTENING),
    ("Соревнуется (Competing)", ActivityType.COMPETING),
]

ACTIVITY_VERBS = ["Играет в", "Смотрит", "Слушает", "Соревнуется в"]

DISPLAY_TYPES: list[tuple[str, StatusDisplayType]] = [
    ("Название приложения", StatusDisplayType.NAME),
    ("Строка State", StatusDisplayType.STATE),
    ("Строка Details", StatusDisplayType.DETAILS),
]

TIMER_MODES = [
    "Без таймера",
    "Прошедшее время",
    "Обратный отсчёт",
]

TEXT_FIELDS = [
    "application_id",
    "details",
    "state",
    "large_image",
    "large_text",
    "small_image",
    "small_text",
    "countdown_minutes",
    "button1_label",
    "button1_url",
    "button2_label",
    "button2_url",
]

DEFAULTS: dict[str, object] = {
    "application_id": "",
    "details": "",
    "state": "",
    "large_image": "",
    "large_text": "",
    "small_image": "",
    "small_text": "",
    "countdown_minutes": "30",
    "button1_label": "",
    "button1_url": "",
    "button2_label": "",
    "button2_url": "",
    "activity_type": 0,
    "status_display_type": 0,
    "timer_mode": 0,
    "auto_restore": 1,
    "auto_reconnect": 1,
    "minimize_to_tray": 1,
    "autostart": 0,
    "saved_start_ts": 0,
    "saved_end_ts": 0,
    "presets": [],
    "active_preset": "",
}

# Поля, которые хранятся внутри каждого пресета (без глобальных настроек поведения).
PRESET_FIELD_KEYS: list[str] = [
    *TEXT_FIELDS,
    "activity_type",
    "status_display_type",
    "timer_mode",
    "saved_start_ts",
    "saved_end_ts",
]

# Поля пресета, которые сравниваются для индикатора «сохранён / изменён».
PRESET_COMPARE_KEYS: list[str] = [
    *TEXT_FIELDS,
    "activity_type",
    "status_display_type",
    "timer_mode",
]


class ValidationError(ValueError):
    """Ошибка проверки полей формы."""


def format_duration(seconds: int) -> str:
    """Форматирует длительность как в Discord: 0:14, 12:34 или 1:02:03."""
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


# --------------------------------------------------------------------------- #
#                            Проверка и сборка данных                          #
# --------------------------------------------------------------------------- #


def validate_application_id(raw: object) -> str:
    client_id = ("" if raw is None else str(raw)).strip()
    if not re.fullmatch(r"\d{15,25}", client_id):
        raise ValidationError(
            "Application ID должен состоять из 15–25 цифр. "
            "Скопируйте его в Developer Portal → ваше приложение → General Information."
        )
    return client_id


def _optional_text(
    raw: object,
    field: str,
    *,
    min_len: int | None = None,
    max_len: int = 128,
) -> str | None:
    value = ("" if raw is None else str(raw)).strip()
    if not value:
        return None
    if min_len is not None and len(value) < min_len:
        raise ValidationError(f"«{field}»: нужно минимум {min_len} символа.")
    if len(value) > max_len:
        raise ValidationError(f"«{field}»: максимум {max_len} символов (сейчас {len(value)}).")
    return value


def _parse_int(raw: object, field: str) -> int:
    value = ("" if raw is None else str(raw)).strip()
    if not re.fullmatch(r"-?\d+", value):
        raise ValidationError(f"«{field}»: введите целое число.")
    return int(value)


def _build_button(label: object, url: object, number: int) -> dict[str, str] | None:
    label_s = ("" if label is None else str(label)).strip()
    url_s = ("" if url is None else str(url)).strip()
    if not label_s and not url_s:
        return None
    if not label_s or not url_s:
        raise ValidationError(
            f"Кнопка {number}: заполните и название, и ссылку — или оставьте оба поля пустыми."
        )
    if len(label_s) > 32:
        raise ValidationError(f"Кнопка {number}: название должно быть не длиннее 32 символов.")
    parsed = urlparse(url_s)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValidationError(f"Кнопка {number}: ссылка должна начинаться с http:// или https://.")
    return {"label": label_s, "url": url_s}


def build_activity_kwargs(form: dict[str, object]) -> tuple[str, dict[str, object]]:
    """Проверяет данные формы и возвращает (application_id, kwargs для Presence.update)."""
    client_id = validate_application_id(form.get("application_id"))

    activity_idx = _parse_int(form.get("activity_type", 0), "Тип активности")
    if not 0 <= activity_idx < len(ACTIVITY_TYPES):
        activity_idx = 0

    display_idx = _parse_int(form.get("status_display_type", 0), "Краткий статус")
    if not 0 <= display_idx < len(DISPLAY_TYPES):
        display_idx = 0

    kwargs: dict[str, object] = {
        "activity_type": ACTIVITY_TYPES[activity_idx][1],
        "status_display_type": DISPLAY_TYPES[display_idx][1],
    }

    details = _optional_text(form.get("details"), "Details", min_len=2, max_len=128)
    state = _optional_text(form.get("state"), "State", min_len=2, max_len=128)
    if details:
        kwargs["details"] = details
    if state:
        kwargs["state"] = state

    large_image = _optional_text(
        form.get("large_image"), "Ключ большого изображения", max_len=256
    )
    large_text = _optional_text(
        form.get("large_text"), "Подпись большого изображения", max_len=128
    )
    if large_text and not large_image:
        raise ValidationError(
            "Для подписи большого изображения сначала укажите ключ изображения из Art Assets."
        )
    if large_image:
        kwargs["large_image"] = large_image
    if large_text:
        kwargs["large_text"] = large_text

    small_image = _optional_text(
        form.get("small_image"), "Ключ малого изображения", max_len=256
    )
    small_text = _optional_text(
        form.get("small_text"), "Подпись малого изображения", max_len=128
    )
    if small_text and not small_image:
        raise ValidationError(
            "Для подписи малого изображения сначала укажите ключ изображения из Art Assets."
        )
    if small_image:
        kwargs["small_image"] = small_image
    if small_text:
        kwargs["small_text"] = small_text

    timer_idx = _parse_int(form.get("timer_mode", 0), "Таймер")
    if not 0 <= timer_idx < len(TIMER_MODES):
        timer_idx = 0

    now = int(time.time())
    if timer_idx == 1:
        kwargs["start"] = now
    elif timer_idx == 2:
        minutes = _parse_int(form.get("countdown_minutes"), "Минуты обратного отсчёта")
        if not 1 <= minutes <= 100000:
            raise ValidationError("Минуты обратного отсчёта: введите целое число от 1 до 100000.")
        kwargs["end"] = now + minutes * 60

    buttons: list[dict[str, str]] = []
    for number, (label_key, url_key) in enumerate(
        (("button1_label", "button1_url"), ("button2_label", "button2_url")), start=1
    ):
        button = _build_button(form.get(label_key), form.get(url_key), number)
        if button:
            buttons.append(button)
    if buttons:
        kwargs["buttons"] = buttons

    return client_id, kwargs


# --------------------------------------------------------------------------- #
#                                  Конфигурация                                #
# --------------------------------------------------------------------------- #


def _clamp_index(value: object, count: int) -> int:
    try:
        index = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return index if 0 <= index < count else 0


def normalize_preset_fields(raw: object) -> dict[str, object]:
    data = raw if isinstance(raw, dict) else {}
    fields: dict[str, object] = {}
    for key in TEXT_FIELDS:
        value = data.get(key, DEFAULTS.get(key, ""))
        fields[key] = "" if value is None else str(value).strip()
    fields["activity_type"] = _clamp_index(data.get("activity_type", 0), len(ACTIVITY_TYPES))
    fields["status_display_type"] = _clamp_index(
        data.get("status_display_type", 0), len(DISPLAY_TYPES)
    )
    fields["timer_mode"] = _clamp_index(data.get("timer_mode", 0), len(TIMER_MODES))
    for key in ("saved_start_ts", "saved_end_ts"):
        try:
            fields[key] = int(data.get(key, 0) or 0)
        except (TypeError, ValueError):
            fields[key] = 0
    return fields


def normalize_presets(raw: object) -> list[dict[str, object]]:
    presets: list[dict[str, object]] = []
    seen: set[str] = set()
    if not isinstance(raw, list):
        return presets
    for item in raw:
        if not isinstance(item, dict):
            continue
        name_raw = item.get("name")
        name = " ".join(("" if name_raw is None else str(name_raw)).split())
        if not name or name in seen:
            continue
        presets.append({"name": name, "fields": normalize_preset_fields(item.get("fields"))})
        seen.add(name)
    return presets


def load_config(path: Path | None = None) -> dict[str, object]:
    cfg = copy.deepcopy(DEFAULTS)
    config_path = CONFIG_PATH if path is None else Path(path)
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg

    for key, default in DEFAULTS.items():
        if key not in raw:
            continue
        value = raw[key]
        if key == "presets":
            cfg[key] = normalize_presets(value)
        elif isinstance(default, int) and not isinstance(default, bool):
            try:
                cfg[key] = int(value)
            except (TypeError, ValueError):
                cfg[key] = default
        elif isinstance(value, (str, int, float)):
            cfg[key] = str(value)
    names = {preset["name"] for preset in cfg["presets"]}  # type: ignore[index]
    if cfg.get("active_preset") not in names:
        cfg["active_preset"] = ""
    return cfg


def save_config(cfg: dict[str, object], path: Path | None = None) -> None:
    config_path = CONFIG_PATH if path is None else Path(path)
    config_path.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


# --------------------------------------------------------------------------- #
#                         Ошибки и фоновый RPC-поток                          #
# --------------------------------------------------------------------------- #


def classify_error(exc: BaseException) -> tuple[str, str]:
    """Возвращает (текст для пользователя, вид ошибки)."""
    kind = "other"
    if isinstance(exc, (DiscordNotFound, InvalidPipe)):
        kind = "connection"
    elif isinstance(exc, InvalidID):
        kind = "invalid"
    elif isinstance(exc, (ConnectionTimeout, ResponseTimeout, PipeClosed)):
        kind = "connection"
    elif isinstance(exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError)):
        kind = "connection"

    if isinstance(exc, (DiscordNotFound, InvalidPipe)):
        msg = (
            "Discord не найден. Запустите Discord для ПК (не веб-версию) и войдите в аккаунт."
        )
    elif isinstance(exc, InvalidID):
        msg = (
            "Неверный Application ID: Discord не знает такого приложения. "
            "Проверьте ID в Developer Portal → General Information."
        )
    elif isinstance(exc, (ConnectionTimeout, ResponseTimeout)):
        msg = "Discord не ответил вовремя. Попробуйте ещё раз."
    elif isinstance(exc, PipeClosed) or isinstance(
        exc, (BrokenPipeError, ConnectionResetError, ConnectionAbortedError)
    ):
        msg = "Соединение с Discord потеряно. Попробуйте обновить статус ещё раз."
    elif isinstance(exc, ServerError):
        kind = "rejected"
        msg = f"Discord отклонил активность: {exc}"
        low = str(exc).lower()
        if "asset" in low or "image" in low:
            msg += (
                " Проверьте ключ изображения: он должен совпадать с именем файла "
                "в Rich Presence → Art Assets (после загрузки подождите пару минут)."
            )
    elif isinstance(exc, DiscordError):
        kind = "rejected"
        msg = f"Ошибка Discord: {exc}"
    elif isinstance(exc, InvalidArgument):
        kind = "rejected"
        msg = f"Discord не принял данные: {exc}"
    else:
        msg = f"Непредвиденная ошибка ({type(exc).__name__}): {exc}"
    return msg, kind


def _safe_close_presence(presence: Presence, *, clear_first: bool) -> None:
    """Аккуратно очищает активность (по возможности) и закрывает соединение/event loop."""
    if clear_first:
        try:
            presence.clear()
        except Exception:
            pass
    try:
        presence.close()
    except Exception:
        pass
    try:
        loop = getattr(presence, "loop", None)
        if loop is not None and not loop.is_closed():
            loop.close()
    except Exception:
        pass


class RpcWorker(threading.Thread):
    """Все вызовы pypresence идут из одного потока со своим asyncio loop."""

    def __init__(self, results: queue.Queue) -> None:
        super().__init__(name="discord-rpc-worker", daemon=True)
        self.cmds: queue.Queue = queue.Queue()
        self.results = results
        self.presence: Presence | None = None
        self.client_id: str | None = None

    # --- интерфейс для GUI ---
    def submit(self, action: str, data: dict | None = None) -> None:
        self.cmds.put((action, data))

    def stop(self, timeout: float = 3.0) -> None:
        self.cmds.put(("shutdown", None))
        self.join(timeout=timeout)

    # --- поток ---
    def run(self) -> None:
        while True:
            action, data = self.cmds.get()
            if action == "shutdown":
                self._disconnect(clear_first=True)
                self.results.put(("shutdown", True, "", ""))
                return
            try:
                if action == "connect":
                    client_id = data["client_id"]  # type: ignore[index]
                    self._connect(client_id)
                    message = f"Подключено к Discord (Application ID {client_id})."
                elif action == "update":
                    message = self._update(data or {})
                elif action == "heartbeat":
                    message = self._heartbeat(data or {})
                elif action == "clear":
                    message = self._clear(data or {})
                elif action == "disconnect":
                    self._disconnect(clear_first=True)
                    message = "Соединение закрыто."
                else:
                    raise ValueError(f"Неизвестное действие: {action}")
                self.results.put((action, True, message, ""))
            except Exception as exc:  # noqa: BLE001 - ошибку показываем в GUI
                message, kind = classify_error(exc)
                self.results.put((action, False, message, kind))

    # --- операции с Discord ---
    @staticmethod
    def _ipc_candidates() -> list[str | None]:
        if sys.platform == "win32":
            paths = discover_ipc_paths()
            return list(paths) if paths else [None]
        return [None]

    def _new_connection(self, client_id: str) -> None:
        last_exc: Exception | None = None
        for ipc_path in self._ipc_candidates():
            # На Windows передаём полный путь к конкретному каналу, чтобы при
            # занятом/недоступном pipe попробовать следующий. На других ОС pipe не нужен.
            kwargs: dict[str, object] = {
                "client_id": client_id,
                "connection_timeout": 5,
                "response_timeout": 5,
            }
            if ipc_path is not None:
                kwargs["pipe"] = ipc_path
            presence = Presence(**kwargs)  # type: ignore[arg-type]
            try:
                presence.connect()
            except Exception as exc:  # noqa: BLE001
                _safe_close_presence(presence, clear_first=False)
                last_exc = exc
                if isinstance(exc, InvalidID):
                    raise
                continue
            self.presence = presence
            self.client_id = client_id
            return
        if last_exc is not None:
            raise last_exc
        raise DiscordNotFound()

    def _disconnect(self, *, clear_first: bool) -> None:
        presence = self.presence
        self.presence = None
        self.client_id = None
        if presence is not None:
            _safe_close_presence(presence, clear_first=clear_first)

    def _connect(self, client_id: str) -> None:
        if self.presence is not None and self.client_id == client_id:
            return
        self._disconnect(clear_first=True)
        self._new_connection(client_id)

    def _ensure_connected(self, client_id: str) -> None:
        if self.presence is None or self.client_id != client_id:
            self._disconnect(clear_first=True)
            self._new_connection(client_id)

    @staticmethod
    def _is_payload_error(exc: BaseException) -> bool:
        return isinstance(exc, (ServerError, DiscordError, InvalidArgument))

    def _update(self, data: dict) -> str:
        client_id: str = data["client_id"]
        kwargs: dict = data["kwargs"]
        try:
            self._ensure_connected(client_id)
            self.presence.update(**kwargs)  # type: ignore[union-attr]
            return "Статус обновлён."
        except Exception as exc:  # noqa: BLE001
            if self._is_payload_error(exc):
                # Discord ответил и отклонил именно полезную нагрузку — соединение живое.
                raise
            # Потерянное соединение (например, Discord перезапустили) — одна попытка переподключения.
            self._disconnect(clear_first=False)
            try:
                self._new_connection(client_id)
                self.presence.update(**kwargs)  # type: ignore[union-attr]
            except Exception:
                self._disconnect(clear_first=False)
                raise
            return "Статус обновлён (соединение с Discord восстановлено)."

    def _heartbeat(self, data: dict) -> str:
        """Тихая проверка связи. Возвращает текст, только если связь была восстановлена."""
        client_id: str = data["client_id"]
        kwargs: dict = data["kwargs"]
        was_connected = self.presence is not None and self.client_id == client_id
        try:
            self._ensure_connected(client_id)
            self.presence.update(**kwargs)  # type: ignore[union-attr]
            return "" if was_connected else "Соединение с Discord восстановлено — статус снова активен."
        except Exception as exc:  # noqa: BLE001
            if self._is_payload_error(exc):
                raise
            self._disconnect(clear_first=False)
            try:
                self._new_connection(client_id)
                self.presence.update(**kwargs)  # type: ignore[union-attr]
            except Exception:
                self._disconnect(clear_first=False)
                raise
            return "Соединение с Discord восстановлено — статус снова активен."

    def _clear(self, data: dict) -> str:
        client_id: str = data["client_id"]
        if self.presence is None or self.client_id != client_id:
            return "Активность и так не установлена."
        try:
            self.presence.clear()
            return "Статус очищен."
        except Exception as exc:  # noqa: BLE001
            if self._is_payload_error(exc):
                raise
            self._disconnect(clear_first=False)
            return "Соединение было потеряно; активность сброшена."


# --------------------------------------------------------------------------- #
#                                Графический интерфейс                         #
# --------------------------------------------------------------------------- #


class RichPresenceApp:
    def __init__(
        self,
        root: tk.Tk,
        config_path: Path | None = None,
        *,
        enable_tray: bool = True,
        start_in_tray: bool = False,
    ) -> None:
        self.root = root
        self.enable_tray = enable_tray
        self.root.title("Кастомный Discord Rich Presence")
        self.root.configure(bg=C_BG)
        self.root.geometry("1060x820")
        self.root.minsize(980, 680)

        self._configure_style()
        self._load_window_icon()

        self.config_path = CONFIG_PATH if config_path is None else Path(config_path)
        self.config = load_config(self.config_path)
        self.vars: dict[str, tk.StringVar] = {}

        def config_int(key: str, default: int = 0) -> int:
            try:
                return int(self.config.get(key, default))
            except (TypeError, ValueError):
                return default

        self.saved_start_ts = config_int("saved_start_ts")
        self.saved_end_ts = config_int("saved_end_ts")
        self.auto_restore_var = tk.BooleanVar(
            master=self.root, value=bool(config_int("auto_restore", 1))
        )
        self.auto_reconnect_var = tk.BooleanVar(
            master=self.root, value=bool(config_int("auto_reconnect", 1))
        )
        self.minimize_to_tray_var = tk.BooleanVar(
            master=self.root, value=bool(config_int("minimize_to_tray", 1))
        )
        # Состояние автозапуска берём из реестра (источник правды), а не только из config.json.
        autostart_on = autostart_registered()
        if autostart_on:
            # Если exe/скрипт перенесли, обновляем путь в записи автозапуска.
            try:
                set_autostart(True)
            except OSError:
                pass
        self.autostart_var = tk.BooleanVar(master=self.root, value=autostart_on)
        self._autostart_updating = False

        self.presets: list[dict[str, object]] = normalize_presets(self.config.get("presets"))
        self.active_preset = str(self.config.get("active_preset", ""))
        if self.active_preset not in {p["name"] for p in self.presets}:
            self.active_preset = ""

        self.results: queue.Queue = queue.Queue()
        self._ui_tasks: queue.Queue = queue.Queue()
        self.worker = RpcWorker(self.results)
        self.worker.start()

        self.busy = False
        self.connected = False
        self._closing = False
        self._buttons: list[ttk.Button] = []
        self._autosave_job: str | None = None
        self._poll_job: str | None = None
        self._auto_restore_job: str | None = None
        self._clock_job: str | None = None
        self._topmost_job: str | None = None
        self._heartbeat_job: str | None = None
        self._heartbeat_inflight = False
        self._reconnect_waiting = False
        self._pending_buttons = False
        self._pending_status: dict[str, object] | None = None
        self._active_status: dict[str, object] | None = None
        self._tray_icon = None
        self._asleep = False
        self._status_text = "Не подключено"

        self._build_ui()
        self._apply_config_to_ui()
        self._update_countdown_state()
        self._refresh_preset_ui()
        self._update_preview()
        self._trace_changes()
        self._fit_window()

        self.root.protocol("WM_DELETE_WINDOW", self._on_close_window)
        self.root.bind("<Unmap>", self._on_window_unmap, add="+")
        self.root.bind("<Control-Return>", lambda _e: self._on_update())
        self.root.bind_all("<Control-KeyPress>", self._on_ctrl_key, add="+")

        self._init_tray()
        self._poll_job = self.root.after(50, self._poll_results)
        if start_in_tray:
            if self._tray_icon is not None:
                self._enter_autostart_idle()
            else:
                # Без трея автозапуск не может «ждать кнопку Включить» — работаем как обычно.
                try:
                    self.root.deiconify()
                except tk.TclError:
                    pass
                self.log(
                    "Автозапуск: системный трей недоступен — запускаюсь в обычном режиме.",
                    "warn",
                )
                self._auto_restore_job = self.root.after(400, self._run_auto_restore)
        else:
            self._auto_restore_job = self.root.after(400, self._run_auto_restore)
        self._clock_job = self.root.after(1000, self._tick_clock)

    # --- внешний вид ---
    def _configure_style(self) -> None:
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure(
            ".",
            background=C_BG,
            foreground=C_TEXT,
            font=("Segoe UI", 9),
            bordercolor=C_BORDER,
            focuscolor=C_BLURPLE,
            troughcolor=C_INPUT,
            fieldbackground=C_INPUT,
        )
        style.configure("TFrame", background=C_BG)
        style.configure("Card.TFrame", background=C_PANEL)
        style.configure("TLabel", background=C_BG, foreground=C_TEXT)
        style.configure(
            "Section.TLabel", background=C_PANEL, foreground=C_TEXT, font=("Segoe UI", 10, "bold")
        )
        style.configure(
            "Field.TLabel", background=C_PANEL, foreground=C_MUTED, font=("Segoe UI", 9)
        )
        style.configure(
            "Hint.TLabel", background=C_PANEL, foreground=C_DIM, font=("Segoe UI", 8)
        )

        style.configure(
            "TEntry",
            fieldbackground=C_INPUT,
            foreground=C_INPUT_TEXT,
            insertcolor=C_INPUT_TEXT,
            bordercolor=C_BORDER,
            lightcolor=C_INPUT,
            darkcolor=C_INPUT,
            padding=5,
            relief="flat",
            font=("Segoe UI", 9),
        )
        style.map(
            "TEntry",
            bordercolor=[("focus", C_BLURPLE)],
            lightcolor=[("focus", C_INPUT)],
            darkcolor=[("focus", C_INPUT)],
            fieldbackground=[("disabled", C_PANEL)],
            foreground=[("disabled", C_DIM)],
        )

        style.configure(
            "TCombobox",
            fieldbackground=C_INPUT,
            background=C_BUTTON,
            foreground=C_INPUT_TEXT,
            arrowcolor=C_MUTED,
            bordercolor=C_BORDER,
            lightcolor=C_INPUT,
            darkcolor=C_INPUT,
            padding=4,
            arrowsize=12,
            relief="flat",
            font=("Segoe UI", 9),
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", C_INPUT), ("disabled", C_PANEL)],
            foreground=[("readonly", C_INPUT_TEXT), ("disabled", C_DIM)],
            selectbackground=[("readonly", C_INPUT)],
            selectforeground=[("readonly", C_INPUT_TEXT)],
            bordercolor=[("focus", C_BLURPLE)],
            arrowcolor=[("disabled", C_DIM)],
        )
        self.root.option_add("*TCombobox*Listbox.background", "#232428")
        self.root.option_add("*TCombobox*Listbox.foreground", C_TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", C_BLURPLE)
        self.root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        self.root.option_add("*TCombobox*Listbox.font", ("Segoe UI", 9))

        style.configure(
            "TSpinbox",
            fieldbackground=C_INPUT,
            background=C_BUTTON,
            foreground=C_INPUT_TEXT,
            arrowcolor=C_MUTED,
            bordercolor=C_BORDER,
            lightcolor=C_INPUT,
            darkcolor=C_INPUT,
            padding=4,
            arrowsize=12,
            insertcolor=C_INPUT_TEXT,
            font=("Segoe UI", 9),
        )
        style.map(
            "TSpinbox",
            bordercolor=[("focus", C_BLURPLE)],
            fieldbackground=[("disabled", C_PANEL)],
            foreground=[("disabled", C_DIM)],
            arrowcolor=[("disabled", C_DIM)],
        )

        def button_style(
            name: str,
            bg: str,
            hover: str,
            pressed: str,
            disabled_bg: str,
            fg: str = "#ffffff",
            disabled_fg: str = "#87898f",
            font: tuple = ("Segoe UI", 9),
            padding: tuple = (10, 7),
        ) -> None:
            style.configure(
                name,
                background=bg,
                foreground=fg,
                font=font,
                bordercolor=bg,
                lightcolor=bg,
                darkcolor=bg,
                focuscolor=bg,
                padding=padding,
                relief="flat",
            )
            style.map(
                name,
                background=[("disabled", disabled_bg), ("pressed", pressed), ("active", hover)],
                foreground=[("disabled", disabled_fg)],
                bordercolor=[("disabled", disabled_bg), ("active", hover), ("pressed", pressed)],
                lightcolor=[("disabled", disabled_bg), ("active", hover), ("pressed", pressed)],
                darkcolor=[("disabled", disabled_bg), ("active", hover), ("pressed", pressed)],
            )

        button_style(
            "Primary.TButton",
            C_BLURPLE,
            C_BLURPLE_HOVER,
            C_BLURPLE_PRESSED,
            "#3c4270",
            font=("Segoe UI", 9, "bold"),
            padding=(12, 7),
        )
        button_style(
            "Secondary.TButton",
            C_BUTTON,
            C_BUTTON_HOVER,
            "#3f4147",
            "#3a3c42",
            padding=(10, 7),
        )
        button_style(
            "Small.TButton",
            C_BUTTON,
            C_BUTTON_HOVER,
            "#3f4147",
            "#3a3c42",
            font=("Segoe UI", 8),
            padding=(8, 4),
        )
        button_style(
            "Ghost.TButton",
            C_PANEL,
            "#404249",
            "#404249",
            C_PANEL,
            fg=C_MUTED,
            disabled_fg=C_DIM,
            font=("Segoe UI", 8),
            padding=(8, 5),
        )
        style.map(
            "Ghost.TButton",
            foreground=[("active", C_TEXT), ("disabled", C_DIM)],
        )
        button_style(
            "Link.TButton",
            C_PANEL,
            C_PANEL,
            C_PANEL,
            C_PANEL,
            fg=C_LINK,
            font=("Segoe UI", 8),
            padding=(4, 6),
        )
        style.map("Link.TButton", foreground=[("active", "#4fc3ff")])

        style.configure(
            "Card.TCheckbutton",
            background=C_PANEL,
            foreground=C_TEXT,
            font=("Segoe UI", 9),
            indicatorcolor=C_BLURPLE,
            indicatorbackground=C_INPUT,
            indicatorforeground="#ffffff",
            bordercolor=C_BORDER,
            focuscolor=C_PANEL,
            padding=(0, 2),
        )
        style.map(
            "Card.TCheckbutton",
            background=[("active", C_PANEL)],
            foreground=[("active", C_TEXT)],
            indicatorcolor=[("selected", C_BLURPLE), ("!selected", C_INPUT)],
            indicatorbackground=[("selected", C_BLURPLE), ("!selected", C_INPUT)],
        )

        style.configure(
            "Vertical.TScrollbar",
            background=C_BUTTON,
            troughcolor=C_INPUT,
            bordercolor=C_INPUT,
            arrowcolor=C_DIM,
            lightcolor=C_BUTTON,
            darkcolor=C_BUTTON,
            relief="flat",
        )
        style.map("Vertical.TScrollbar", background=[("active", C_BUTTON_HOVER)])

    def _load_window_icon(self) -> None:
        try:
            if sys.platform == "win32" and ICON_ICO.exists():
                self.root.iconbitmap(default=str(ICON_ICO))
            elif ICON_PNG.exists():
                self._window_icon = tk.PhotoImage(file=str(ICON_PNG))
                self.root.iconphoto(True, self._window_icon)
        except Exception:
            pass

    def _fit_window(self) -> None:
        self.root.update_idletasks()
        req_w = self.root.winfo_reqwidth()
        req_h = self.root.winfo_reqheight()
        scr_w = self.root.winfo_screenwidth()
        scr_h = self.root.winfo_screenheight()
        width = min(max(1040, req_w), max(900, scr_w - 60))
        height = min(max(800, req_h), max(620, scr_h - 90))
        x = max(0, (scr_w - width) // 2)
        y = max(0, (scr_h - height) // 2 - 20)
        self.root.geometry(f"{width}x{height}+{x}+{y}")
        self.root.minsize(min(980, width), min(680, height))

    # --- построение интерфейса ---
    def _build_ui(self) -> None:
        self._build_header()

        # Нижняя панель действий.
        footer = tk.Frame(self.root, bg=C_PANEL)
        footer.pack(side="bottom", fill="x")
        finner = tk.Frame(footer, bg=C_PANEL)
        finner.pack(fill="x", padx=14, pady=9)

        buttons_row = tk.Frame(finner, bg=C_PANEL)
        buttons_row.pack(fill="x")
        self.btn_update = ttk.Button(
            buttons_row,
            text="Обновить статус  (Ctrl+Enter)",
            style="Primary.TButton",
            command=self._on_update,
        )
        self.btn_update.pack(side="left", padx=(0, 8))
        self.btn_clear = ttk.Button(
            buttons_row, text="Очистить статус", style="Secondary.TButton", command=self._on_clear
        )
        self.btn_clear.pack(side="left", padx=(0, 8))
        self.btn_disconnect = ttk.Button(
            buttons_row, text="Отключиться", style="Secondary.TButton", command=self._on_disconnect
        )
        self.btn_disconnect.pack(side="left", padx=(0, 8))
        self.btn_save = ttk.Button(
            buttons_row, text="Сохранить", style="Secondary.TButton", command=self._on_save
        )
        self.btn_save.pack(side="left")
        tk.Label(
            buttons_row,
            text="Автосохранение: config.json",
            bg=C_PANEL,
            fg=C_DIM,
            font=("Segoe UI", 8),
        ).pack(side="right")

        options_row = tk.Frame(finner, bg=C_PANEL)
        options_row.pack(fill="x", pady=(8, 0))
        self.auto_restore_check = ttk.Checkbutton(
            options_row,
            text="Автовосстановление при запуске",
            variable=self.auto_restore_var,
            style="Card.TCheckbutton",
        )
        self.auto_restore_check.pack(side="left", padx=(0, 18))
        self.auto_reconnect_check = ttk.Checkbutton(
            options_row,
            text="Автопереподключение",
            variable=self.auto_reconnect_var,
            style="Card.TCheckbutton",
        )
        self.auto_reconnect_check.pack(side="left", padx=(0, 18))
        self.tray_check = ttk.Checkbutton(
            options_row,
            text="Сворачивать в трей",
            variable=self.minimize_to_tray_var,
            style="Card.TCheckbutton",
        )
        self.tray_check.pack(side="left", padx=(0, 18))
        if not TRAY_AVAILABLE:
            self.tray_check.configure(state="disabled")
        self.autostart_check = ttk.Checkbutton(
            options_row,
            text="Автозапуск в Windows",
            variable=self.autostart_var,
            style="Card.TCheckbutton",
        )
        self.autostart_check.pack(side="left")
        if not AUTOSTART_SUPPORTED:
            self.autostart_check.configure(state="disabled")

        self._buttons.extend([self.btn_update, self.btn_clear, self.btn_disconnect, self.btn_save])

        # Основная область: слева — поля, справа — пресеты, предпросмотр и журнал.
        body = tk.Frame(self.root, bg=C_BG)
        body.pack(fill="both", expand=True, padx=14, pady=(10, 8))
        body.columnconfigure(0, weight=5)
        body.columnconfigure(1, weight=4)
        body.rowconfigure(0, weight=1)

        left = ttk.Frame(body, style="TFrame")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        left.columnconfigure(0, weight=1)

        right = ttk.Frame(body, style="TFrame")
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(2, weight=1)

        self._build_connection_section(left)
        self._build_activity_section(left)
        self._build_images_section(left)
        self._build_timer_section(left)
        self._build_buttons_section(left)

        self._build_presets_section(right)
        self._build_preview_section(right)
        self._build_log_section(right)

    def _build_header(self) -> None:
        header = tk.Frame(self.root, bg=C_HEADER)
        header.pack(side="top", fill="x")
        hinner = tk.Frame(header, bg=C_HEADER)
        hinner.pack(fill="x", padx=14, pady=9)

        try:
            if ICON_PNG.exists():
                raw_icon = tk.PhotoImage(file=str(ICON_PNG))
                factor = max(1, raw_icon.width() // 32)
                self._header_icon = raw_icon.subsample(factor)
                tk.Label(hinner, image=self._header_icon, bg=C_HEADER).pack(
                    side="left", padx=(0, 10)
                )
        except Exception:
            pass

        title_box = tk.Frame(hinner, bg=C_HEADER)
        title_box.pack(side="left")
        tk.Label(
            title_box, text="Rich Presence", bg=C_HEADER, fg=C_TEXT, font=("Segoe UI", 13, "bold")
        ).pack(anchor="w")
        tk.Label(
            title_box,
            text="Кастомный статус Discord",
            bg=C_HEADER,
            fg=C_DIM,
            font=("Segoe UI", 8),
        ).pack(anchor="w")

        self.conn_status = tk.Label(
            hinner,
            text="● Не подключено",
            bg=C_PANEL,
            fg=C_DIM,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=4,
        )
        self.conn_status.pack(side="right")
        self.btn_tray = ttk.Button(
            hinner,
            text="Скрыть в трей",
            style="Ghost.TButton",
            command=self._on_hide_to_tray,
        )
        self.btn_tray.pack(side="right", padx=(0, 8))

    def _make_card(
        self, parent: ttk.Frame, title: str, hint: str = "", *, expand: bool = False
    ) -> tuple[ttk.Frame, ttk.Frame, tk.Label]:
        card = ttk.Frame(parent, style="Card.TFrame")
        header = ttk.Frame(card, style="Card.TFrame")
        header.pack(fill="x", padx=12, pady=(9, 0))
        ttk.Label(header, text=title, style="Section.TLabel").pack(side="left")
        hint_label = tk.Label(
            header, text=hint, bg=C_PANEL, fg=C_DIM, font=("Segoe UI", 8)
        )
        if hint:
            hint_label.pack(side="right")
        body = ttk.Frame(card, style="Card.TFrame")
        if expand:
            body.pack(fill="both", expand=True, padx=12, pady=(6, 9))
        else:
            body.pack(fill="x", padx=12, pady=(6, 9))
        return card, body, hint_label

    def _build_connection_section(self, parent: ttk.Frame) -> None:
        card, body, _ = self._make_card(parent, "Приложение Discord")
        card.pack(fill="x", pady=(0, 8))

        row = ttk.Frame(body, style="Card.TFrame")
        row.pack(fill="x")
        row.columnconfigure(0, weight=1)
        self.id_entry = ttk.Entry(
            row, textvariable=self._var("application_id"), font=("Consolas", 10)
        )
        self.id_entry.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.btn_connect = ttk.Button(
            row, text="Проверить", style="Secondary.TButton", command=self._on_connect
        )
        self.btn_connect.grid(row=0, column=1, padx=(0, 6))
        self.btn_portal = ttk.Button(
            row, text="Developer Portal ↗", style="Link.TButton", command=self._on_open_portal
        )
        self.btn_portal.grid(row=0, column=2)

        ttk.Label(
            body,
            text=(
                "Application ID: Developer Portal → General Information. Название приложения "
                "показывается как «Играет в …»; картинки — Rich Presence → Art Assets (имя = ключ)."
            ),
            style="Hint.TLabel",
            wraplength=500,
            justify="left",
        ).pack(anchor="w", pady=(6, 0))
        self._buttons.append(self.btn_connect)

    def _build_activity_section(self, parent: ttk.Frame) -> None:
        card, body, _ = self._make_card(parent, "Активность")
        card.pack(fill="x", pady=(0, 8))

        top = ttk.Frame(body, style="Card.TFrame")
        top.pack(fill="x", pady=(0, 2))
        ttk.Label(top, text="Тип", style="Field.TLabel").pack(side="left")
        self.activity_box = ttk.Combobox(
            top,
            state="readonly",
            width=20,
            values=[label for label, _ in ACTIVITY_TYPES],
            font=("Segoe UI", 9),
        )
        self.activity_box.pack(side="left", padx=(6, 14))
        ttk.Label(top, text="Краткий статус", style="Field.TLabel").pack(side="left")
        self.display_box = ttk.Combobox(
            top,
            state="readonly",
            width=22,
            values=[label for label, _ in DISPLAY_TYPES],
            font=("Segoe UI", 9),
        )
        self.display_box.pack(side="left", padx=(6, 0), fill="x", expand=True)

        for label, key in (("Details (строка 1)", "details"), ("State (строка 2)", "state")):
            row = ttk.Frame(body, style="Card.TFrame")
            row.pack(fill="x", pady=(5, 0))
            ttk.Label(row, text=label, style="Field.TLabel", width=16).pack(side="left")
            ttk.Entry(row, textvariable=self._var(key)).pack(side="left", fill="x", expand=True)

        ttk.Label(
            body,
            text=(
                "Текст от 2 до 128 символов, можно оставить пустым. Краткий статус — строка под "
                "ником в списке участников."
            ),
            style="Hint.TLabel",
            wraplength=500,
            justify="left",
        ).pack(anchor="w", pady=(6, 0))

    def _build_images_section(self, parent: ttk.Frame) -> None:
        card, body, _ = self._make_card(parent, "Изображения")
        card.pack(fill="x", pady=(0, 8))

        grid = ttk.Frame(body, style="Card.TFrame")
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=3)
        grid.columnconfigure(3, weight=2)
        specs = (
            ("Большое", "large_image", "Подпись", "large_text"),
            ("Малое", "small_image", "Подпись", "small_text"),
        )
        for row_idx, (label1, key1, label2, key2) in enumerate(specs):
            pad_top = 0 if row_idx == 0 else 5
            ttk.Label(grid, text=label1, style="Field.TLabel").grid(
                row=row_idx, column=0, sticky="w", padx=(0, 6), pady=(pad_top, 0)
            )
            ttk.Entry(grid, textvariable=self._var(key1)).grid(
                row=row_idx, column=1, sticky="ew", padx=(0, 10), pady=(pad_top, 0)
            )
            ttk.Label(grid, text=label2, style="Field.TLabel").grid(
                row=row_idx, column=2, sticky="w", padx=(0, 6), pady=(pad_top, 0)
            )
            ttk.Entry(grid, textvariable=self._var(key2)).grid(
                row=row_idx, column=3, sticky="ew", pady=(pad_top, 0)
            )

        ttk.Label(
            body,
            text=(
                "Ключ — имя ассета в Art Assets (например, logo); подпись видна при наведении "
                "и только вместе с ключом."
            ),
            style="Hint.TLabel",
            wraplength=500,
            justify="left",
        ).pack(anchor="w", pady=(6, 0))

    def _build_timer_section(self, parent: ttk.Frame) -> None:
        card, body, _ = self._make_card(parent, "Таймер")
        card.pack(fill="x", pady=(0, 8))

        row = ttk.Frame(body, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="Режим", style="Field.TLabel").pack(side="left")
        self.timer_box = ttk.Combobox(
            row,
            state="readonly",
            width=20,
            values=TIMER_MODES,
            font=("Segoe UI", 9),
        )
        self.timer_box.pack(side="left", padx=(6, 14))
        ttk.Label(row, text="Минут", style="Field.TLabel").pack(side="left")
        self.countdown_spin = ttk.Spinbox(
            row,
            from_=1,
            to=100000,
            width=7,
            textvariable=self._var("countdown_minutes"),
            font=("Segoe UI", 9),
        )
        self.countdown_spin.pack(side="left", padx=(6, 10))
        ttk.Label(row, text="для обратного отсчёта", style="Hint.TLabel").pack(side="left")

        ttk.Label(
            body,
            text=(
                "«Прошедшее время» стартует при обновлении статуса; для отсчёта укажите "
                "целое число минут."
            ),
            style="Hint.TLabel",
            wraplength=500,
            justify="left",
        ).pack(anchor="w", pady=(6, 0))

    def _build_buttons_section(self, parent: ttk.Frame) -> None:
        card, body, _ = self._make_card(parent, "Кнопки в карточке")
        card.pack(fill="x")

        grid = ttk.Frame(body, style="Card.TFrame")
        grid.pack(fill="x")
        grid.columnconfigure(1, weight=1)
        grid.columnconfigure(3, weight=2)
        for row_idx, number in enumerate((1, 2)):
            pad_top = 0 if row_idx == 0 else 5
            ttk.Label(grid, text=f"Кнопка {number}", style="Field.TLabel").grid(
                row=row_idx, column=0, sticky="w", padx=(0, 6), pady=(pad_top, 0)
            )
            ttk.Entry(grid, textvariable=self._var(f"button{number}_label")).grid(
                row=row_idx, column=1, sticky="ew", padx=(0, 10), pady=(pad_top, 0)
            )
            ttk.Label(grid, text="URL", style="Field.TLabel").grid(
                row=row_idx, column=2, sticky="w", padx=(0, 6), pady=(pad_top, 0)
            )
            ttk.Entry(grid, textvariable=self._var(f"button{number}_url")).grid(
                row=row_idx, column=3, sticky="ew", pady=(pad_top, 0)
            )

        ttk.Label(
            body,
            text=(
                "Оба поля кнопки или оба пустые: текст ≤ 32 символов, ссылка http(s). "
                "Видны только другим пользователям — не в вашей карточке."
            ),
            style="Hint.TLabel",
            wraplength=500,
            justify="left",
        ).pack(anchor="w", pady=(6, 0))

    def _build_presets_section(self, parent: ttk.Frame) -> None:
        card, body, self.preset_indicator = self._make_card(
            parent, "Пресеты", hint="новые настройки"
        )
        card.pack(fill="x", pady=(0, 8))

        self.preset_box = ttk.Combobox(body, state="readonly", values=[], font=("Segoe UI", 9))
        self.preset_box.pack(fill="x")
        self.preset_box.bind("<<ComboboxSelected>>", self._on_preset_selected)

        row = ttk.Frame(body, style="Card.TFrame")
        row.pack(fill="x", pady=(6, 0))
        self.btn_preset_save_as = ttk.Button(
            row, text="Сохранить как…", style="Small.TButton", command=self._on_preset_save_as
        )
        self.btn_preset_save_as.pack(side="left", padx=(0, 6))
        self.btn_preset_overwrite = ttk.Button(
            row, text="Перезаписать", style="Small.TButton", command=self._on_preset_overwrite
        )
        self.btn_preset_overwrite.pack(side="left", padx=(0, 6))
        self.btn_preset_delete = ttk.Button(
            row, text="Удалить", style="Small.TButton", command=self._on_preset_delete
        )
        self.btn_preset_delete.pack(side="left")

    def _build_preview_section(self, parent: ttk.Frame) -> None:
        card, body, _ = self._make_card(parent, "Предпросмотр", hint="так видят другие")
        card.pack(fill="x", pady=(0, 8))

        top = ttk.Frame(body, style="Card.TFrame")
        top.pack(fill="x")
        self.preview_avatar = tk.Frame(
            top,
            bg=C_INPUT,
            width=64,
            height=64,
            highlightthickness=1,
            highlightbackground=C_BORDER,
        )
        self.preview_avatar.pack(side="left", anchor="n")
        self.preview_avatar.pack_propagate(False)
        self.preview_avatar_label = tk.Label(
            self.preview_avatar,
            text="нет\nкартинки",
            bg=C_INPUT,
            fg=C_DIM,
            font=("Segoe UI", 8),
            justify="center",
            wraplength=58,
        )
        self.preview_avatar_label.pack(fill="both", expand=True)
        self.preview_small_badge = tk.Label(
            self.preview_avatar,
            text="",
            bg=C_BLURPLE,
            fg="#ffffff",
            font=("Segoe UI", 7, "bold"),
            padx=3,
        )

        text_col = ttk.Frame(top, style="Card.TFrame")
        text_col.pack(side="left", fill="both", expand=True, padx=(10, 0))
        self.preview_title = tk.Label(
            text_col,
            text="",
            bg=C_PANEL,
            fg=C_TEXT,
            font=("Segoe UI", 10, "bold"),
            anchor="w",
            justify="left",
            wraplength=310,
        )
        self.preview_title.pack(fill="x")
        self.preview_details = tk.Label(
            text_col,
            text="",
            bg=C_PANEL,
            fg=C_TEXT,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
            wraplength=310,
        )
        self.preview_details.pack(fill="x", pady=(3, 0))
        self.preview_state = tk.Label(
            text_col,
            text="",
            bg=C_PANEL,
            fg=C_MUTED,
            font=("Segoe UI", 9),
            anchor="w",
            justify="left",
            wraplength=310,
        )
        self.preview_state.pack(fill="x")
        self.preview_timer = tk.Label(
            text_col,
            text="",
            bg=C_PANEL,
            fg=C_MUTED,
            font=("Segoe UI", 9),
            anchor="w",
        )
        self.preview_timer.pack(fill="x", pady=(3, 0))

        self.preview_buttons = ttk.Frame(body, style="Card.TFrame")
        self.preview_buttons.pack(fill="x", pady=(10, 0))
        self.preview_btn_widgets: list[tk.Button] = []
        for _ in range(2):
            btn = tk.Button(
                self.preview_buttons,
                text="",
                bg=C_BUTTON,
                fg=C_TEXT,
                activebackground=C_BUTTON_HOVER,
                activeforeground=C_TEXT,
                relief="flat",
                bd=0,
                highlightthickness=0,
                font=("Segoe UI", 9, "bold"),
                pady=5,
                cursor="hand2",
            )
            self.preview_btn_widgets.append(btn)
        self.preview_buttons_empty = tk.Label(
            self.preview_buttons,
            text="Кнопки не заданы",
            bg=C_PANEL,
            fg=C_DIM,
            font=("Segoe UI", 8),
        )

    def _build_log_section(self, parent: ttk.Frame) -> None:
        card, body, _ = self._make_card(parent, "Журнал", expand=True)
        card.pack(fill="both", expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        self.log_text = tk.Text(
            body,
            width=40,
            height=5,
            wrap="word",
            state="disabled",
            font=("Consolas", 9),
            relief="flat",
            background=C_INPUT,
            foreground="#dbdee1",
            insertbackground=C_TEXT,
            highlightthickness=1,
            highlightbackground=C_INPUT,
            highlightcolor=C_INPUT,
            padx=8,
            pady=6,
            selectbackground=C_BLURPLE,
            selectforeground="#ffffff",
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")
        scrollbar = ttk.Scrollbar(
            body,
            orient="vertical",
            command=self.log_text.yview,
            style="Vertical.TScrollbar",
        )
        scrollbar.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scrollbar.set)

        self.log_text.tag_configure("time", foreground=C_DIM)
        self.log_text.tag_configure("info", foreground="#dbdee1")
        self.log_text.tag_configure("ok", foreground=C_GREEN)
        self.log_text.tag_configure("error", foreground=C_RED)
        self.log_text.tag_configure("warn", foreground=C_YELLOW)

    def _var(self, key: str) -> tk.StringVar:
        if key not in self.vars:
            self.vars[key] = tk.StringVar(
                master=self.root, value=str(self.config.get(key, DEFAULTS.get(key, "")))
            )
        return self.vars[key]

    def _apply_config_to_ui(self) -> None:
        def safe_index(key: str, count: int) -> int:
            try:
                value = int(self.config.get(key, 0))
            except (TypeError, ValueError):
                value = 0
            return value if 0 <= value < count else 0

        self.activity_box.current(safe_index("activity_type", len(ACTIVITY_TYPES)))
        self.display_box.current(safe_index("status_display_type", len(DISPLAY_TYPES)))
        self.timer_box.current(safe_index("timer_mode", len(TIMER_MODES)))

    # --- пресеты ---
    def _find_preset(self, name: str) -> dict[str, object] | None:
        for preset in self.presets:
            if preset.get("name") == name:
                return preset
        return None

    def _collect_form_fields(self) -> dict[str, object]:
        form: dict[str, object] = {key: self.vars[key].get().strip() for key in TEXT_FIELDS}

        def box_index(box: ttk.Combobox, count: int) -> int:
            value = box.current()
            return value if 0 <= value < count else 0

        form["activity_type"] = box_index(self.activity_box, len(ACTIVITY_TYPES))
        form["status_display_type"] = box_index(self.display_box, len(DISPLAY_TYPES))
        form["timer_mode"] = box_index(self.timer_box, len(TIMER_MODES))
        return form

    def _preset_snapshot_full(self) -> dict[str, object]:
        form = self._collect_form_fields()
        fields = {key: form.get(key, DEFAULTS.get(key, "")) for key in PRESET_FIELD_KEYS}
        # Таймер в пресете не хранит рантайм-метки: при загрузке отсчёт начнётся заново.
        fields["saved_start_ts"] = 0
        fields["saved_end_ts"] = 0
        return normalize_preset_fields(fields)

    def _preset_is_modified(self, preset: dict[str, object]) -> bool:
        current = self._collect_form_fields()
        saved = normalize_preset_fields(preset.get("fields"))
        return any(current.get(key) != saved.get(key) for key in PRESET_COMPARE_KEYS)

    def _update_preset_indicator(self) -> None:
        if not hasattr(self, "preset_indicator"):
            return
        preset = self._find_preset(self.active_preset)
        if preset is None:
            self.preset_indicator.configure(text="новые настройки", fg=C_DIM)
        elif self._preset_is_modified(preset):
            self.preset_indicator.configure(text="● есть изменения", fg=C_YELLOW)
        else:
            self.preset_indicator.configure(text="✓ сохранён", fg=C_GREEN)

    def _refresh_preset_ui(self) -> None:
        if not hasattr(self, "preset_box"):
            return
        names = [str(preset["name"]) for preset in self.presets]
        if self.active_preset not in names:
            self.active_preset = ""
        if names:
            self.preset_box.configure(values=names)
            self.preset_box.set(self.active_preset if self.active_preset else "Выберите пресет…")
        else:
            self.preset_box.configure(values=["Пресетов пока нет"])
            self.preset_box.set("Пресетов пока нет")
        state = "normal" if self.active_preset else "disabled"
        self.btn_preset_overwrite.configure(state=state)
        self.btn_preset_delete.configure(state=state)
        self._update_preset_indicator()

    def _apply_preset_fields(self, fields: dict[str, object]) -> None:
        for key in TEXT_FIELDS:
            value = fields.get(key, DEFAULTS.get(key, ""))
            self._var(key).set("" if value is None else str(value))
        self.activity_box.current(_clamp_index(fields.get("activity_type", 0), len(ACTIVITY_TYPES)))
        self.display_box.current(
            _clamp_index(fields.get("status_display_type", 0), len(DISPLAY_TYPES))
        )
        self.timer_box.current(_clamp_index(fields.get("timer_mode", 0), len(TIMER_MODES)))
        self.saved_start_ts = 0
        self.saved_end_ts = 0
        self._update_countdown_state()

    def _on_preset_selected(self, _event: object = None) -> None:
        name = self.preset_box.get().strip()
        preset = self._find_preset(name)
        if preset is None:
            return
        self._apply_preset_fields(preset.get("fields", {}))  # type: ignore[arg-type]
        self.active_preset = name
        self._cancel_autosave()
        self._save_current_config()
        self._refresh_preset_ui()
        self._update_preview()
        self.log(
            f"Загружен пресет «{name}». Нажмите «Обновить статус», чтобы применить его в Discord.",
            "info",
        )

    def _on_preset_save_as(self) -> None:
        initial = self.active_preset or ""
        raw_name = simpledialog.askstring(
            "Сохранить пресет",
            "Название пресета:",
            initialvalue=initial,
            parent=self.root,
        )
        if raw_name is None:
            return
        name = " ".join(raw_name.split())
        if not name:
            messagebox.showwarning("Пресеты", "Введите название пресета.", parent=self.root)
            return
        if len(name) > 48:
            messagebox.showwarning(
                "Пресеты", "Название пресета должно быть не длиннее 48 символов.", parent=self.root
            )
            return
        existing = self._find_preset(name)
        if existing is not None:
            if not messagebox.askyesno(
                "Пресет уже существует",
                f"Пресет «{name}» уже есть. Заменить его текущими настройками?",
                parent=self.root,
            ):
                return
            existing["fields"] = self._preset_snapshot_full()
        else:
            self.presets.append({"name": name, "fields": self._preset_snapshot_full()})
        self.active_preset = name
        self._cancel_autosave()
        self._save_current_config()
        self._refresh_preset_ui()
        self.log(f"Пресет «{name}» сохранён.", "ok")

    def _on_preset_overwrite(self) -> None:
        if not self.active_preset:
            return
        preset = self._find_preset(self.active_preset)
        if preset is None:
            self.active_preset = ""
            self._refresh_preset_ui()
            return
        preset["fields"] = self._preset_snapshot_full()
        self._cancel_autosave()
        self._save_current_config()
        self._refresh_preset_ui()
        self.log(f"Пресет «{self.active_preset}» обновлён текущими настройками.", "ok")

    def _on_preset_delete(self) -> None:
        if not self.active_preset:
            return
        name = self.active_preset
        if not messagebox.askyesno(
            "Удалить пресет",
            f"Удалить пресет «{name}»? Текущие настройки останутся в форме.",
            parent=self.root,
        ):
            return
        self.presets = [p for p in self.presets if p.get("name") != name]
        self.active_preset = ""
        self._cancel_autosave()
        self._save_current_config()
        self._refresh_preset_ui()
        self.log(f"Пресет «{name}» удалён.", "info")

    # --- предпросмотр ---
    @staticmethod
    def _shorten(text: str, limit: int) -> str:
        return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"

    def _update_preview(self) -> None:
        if not hasattr(self, "preview_title"):
            return
        idx = self.activity_box.current()
        if not 0 <= idx < len(ACTIVITY_VERBS):
            idx = 0
        self.preview_title.configure(text=f"{ACTIVITY_VERBS[idx]} «Название приложения»")

        details = self.vars["details"].get().strip()
        state = self.vars["state"].get().strip()
        if details:
            self.preview_details.configure(text=self._shorten(details, 64), fg=C_TEXT)
        else:
            self.preview_details.configure(text="Строка Details", fg=C_DIM)
        if state:
            self.preview_state.configure(text=self._shorten(state, 64), fg=C_MUTED)
        else:
            self.preview_state.configure(text="Строка State", fg=C_DIM)

        large = self.vars["large_image"].get().strip()
        if large:
            self.preview_avatar_label.configure(
                text=self._shorten(large, 10), fg=C_TEXT
            )
        else:
            self.preview_avatar_label.configure(text="нет\nкартинки", fg=C_DIM)
        small = self.vars["small_image"].get().strip()
        if small:
            self.preview_small_badge.configure(text=self._shorten(small, 5))
            self.preview_small_badge.place(relx=0.98, rely=0.98, anchor="se")
        else:
            self.preview_small_badge.place_forget()

        valid_buttons: list[tuple[str, str]] = []
        for number in (1, 2):
            label = self.vars[f"button{number}_label"].get().strip()
            url = self.vars[f"button{number}_url"].get().strip()
            parsed = urlparse(url)
            if label and parsed.scheme in ("http", "https") and parsed.netloc:
                valid_buttons.append((label, url))

        for widget in (self.preview_btn_widgets[0], self.preview_btn_widgets[1], self.preview_buttons_empty):
            widget.pack_forget()
        if valid_buttons:
            for index, (label, url) in enumerate(valid_buttons):
                button = self.preview_btn_widgets[index]
                button.configure(
                    text=self._shorten(label, 32),
                    command=lambda target=url: self._open_preview_url(target),
                )
                button.pack(fill="x", pady=(0, 6 if index == 0 else 0))
        else:
            self.preview_buttons_empty.pack(anchor="w")

        self._update_preview_timer()

    def _update_preview_timer(self) -> None:
        if not hasattr(self, "preview_timer"):
            return
        mode = self.timer_box.current()
        now = int(time.time())
        text = ""
        if mode == 1:
            elapsed = max(0, now - self.saved_start_ts) if self.saved_start_ts > 0 else 0
            text = "⏱ " + format_duration(elapsed)
        elif mode == 2:
            if self.saved_end_ts > 0:
                remaining = max(0, self.saved_end_ts - now)
            else:
                raw = self.vars["countdown_minutes"].get().strip()
                try:
                    minutes = int(raw)
                except ValueError:
                    minutes = 0
                remaining = max(0, minutes) * 60
            text = "⏱ " + format_duration(remaining)
        self.preview_timer.configure(text=text)

    def _open_preview_url(self, url: str) -> None:
        webbrowser.open(url)
        self.log(f"Открыта ссылка кнопки: {url}", "info")

    def _tick_clock(self) -> None:
        self._clock_job = None
        if self._closing:
            return
        self._update_preview_timer()
        self._clock_job = self.root.after(1000, self._tick_clock)

    # --- горячие клавиши ---
    def _on_ctrl_key(self, event: tk.Event) -> str | None:
        """Ctrl+C/V/X/A в любой раскладке (Tk не ловит их в русской раскладке)."""
        try:
            state = int(getattr(event, "state", 0))
        except (TypeError, ValueError):
            return None
        if not (state & 0x0004):  # Control
            return None

        keysym = str(getattr(event, "keysym", "")).lower()
        if sys.platform == "win32":
            # event.keycode на Windows — виртуальный код клавиши (VK), он не зависит от раскладки.
            vk = int(getattr(event, "keycode", 0) or 0)
            name = {65: "SelectAll", 67: "Copy", 86: "Paste", 88: "Cut"}.get(vk)
            if name is None or keysym in ("a", "c", "v", "x"):
                # Латиницу Tk обрабатывает сам; не вставляем/копируем дважды.
                return None
        else:
            if keysym in ("a", "c", "v", "x"):
                return None
            name = {
                "a": "SelectAll", "ф": "SelectAll", "cyrillic_ef": "SelectAll",
                "c": "Copy", "с": "Copy", "cyrillic_es": "Copy",
                "v": "Paste", "м": "Paste", "cyrillic_em": "Paste",
                "x": "Cut", "ч": "Cut", "cyrillic_che": "Cut",
            }.get(keysym)
            if name is None:
                return None

        widget = getattr(event, "widget", None)
        if widget is None:
            return None
        try:
            widget.event_generate(f"<<{name}>>")
        except tk.TclError:
            return None
        return "break"

    # --- автосохранение и трассировка изменений ---
    def _trace_changes(self) -> None:
        for var in self.vars.values():
            var.trace_add("write", self._on_setting_changed)
        for var in (self.auto_restore_var, self.minimize_to_tray_var):
            var.trace_add("write", self._on_setting_changed)
        self.auto_reconnect_var.trace_add("write", self._on_auto_reconnect_changed)
        self.autostart_var.trace_add("write", self._on_autostart_changed)
        self.activity_box.bind("<<ComboboxSelected>>", self._on_choice_changed, add="+")
        self.display_box.bind("<<ComboboxSelected>>", self._on_choice_changed, add="+")
        self.timer_box.bind("<<ComboboxSelected>>", self._on_timer_mode_changed, add="+")

    def _on_setting_changed(self, *args: object) -> None:
        if (
            args
            and str(args[0]) == str(self.vars.get("countdown_minutes"))
            and self.timer_box.current() == 2
        ):
            # Пользователь изменил минуты — прежний дедлайн больше не актуален.
            self.saved_end_ts = 0
        self._schedule_autosave()
        self._update_preview()
        self._update_preset_indicator()

    def _on_choice_changed(self, _event: object = None) -> None:
        self._on_setting_changed()

    def _on_timer_mode_changed(self, _event: object = None) -> None:
        self.saved_start_ts = 0
        self.saved_end_ts = 0
        self._update_countdown_state()
        self._on_setting_changed()

    def _on_auto_reconnect_changed(self, *_args: object) -> None:
        self._schedule_autosave()
        if self.auto_reconnect_var.get():
            if self._active_status is not None and not self._heartbeat_inflight:
                self._schedule_heartbeat(1000)
        else:
            self._cancel_heartbeat()

    def _on_autostart_changed(self, *_args: object) -> None:
        if self._closing or self._autostart_updating:
            return
        want = bool(self.autostart_var.get())
        try:
            set_autostart(want)
        except OSError as exc:
            self._autostart_updating = True
            try:
                self.autostart_var.set(not want)
            finally:
                self._autostart_updating = False
            self.log(f"Не удалось изменить автозапуск Windows: {exc}", "error")
            return
        if want:
            self.log(
                "Автозапуск включён: при входе в Windows программа стартует свёрнутой в трей "
                "и ждёт команды «Включить» в меню трея.",
                "ok",
            )
        else:
            self.log("Автозапуск Windows отключён.", "info")
        self._schedule_autosave()

    def _cancel_autosave(self) -> None:
        if self._autosave_job is not None:
            try:
                self.root.after_cancel(self._autosave_job)
            except tk.TclError:
                pass
            self._autosave_job = None

    def _schedule_autosave(self) -> None:
        if self._closing:
            return
        self._cancel_autosave()
        self._autosave_job = self.root.after(500, self._autosave_now)

    def _autosave_now(self) -> None:
        self._autosave_job = None
        if self._closing:
            return
        self._save_current_config()

    # --- журнал и статус ---
    def log(self, text: str, level: str = "info") -> None:
        if not hasattr(self, "log_text"):
            return
        self.log_text.configure(state="normal")
        timestamp = time.strftime("%H:%M:%S")
        self.log_text.insert("end", f"[{timestamp}] ", "time")
        self.log_text.insert("end", f"{text}\n", level)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _set_connected_status(self, text: str, color: str) -> None:
        self._status_text = text
        self.conn_status.configure(text=f"● {text}", fg=color)
        self._update_tray_title(text)

    def _set_busy(self, busy: bool, pending_action: str = "") -> None:
        self.busy = busy
        state = "disabled" if busy else "normal"
        for button in self._buttons:
            button.configure(state=state)
        if busy:
            labels = {
                "connect": "Подключение…",
                "update": "Отправка статуса…",
                "clear": "Очистка статуса…",
                "disconnect": "Отключение…",
            }
            if pending_action in labels:
                self._set_connected_status(labels[pending_action], C_YELLOW)

    def _update_countdown_state(self) -> None:
        mode = self.timer_box.current()
        self.countdown_spin.configure(state="normal" if mode == 2 and not self.busy else "disabled")

    def _collect_config(self) -> dict[str, object]:
        cfg = self._collect_form_fields()
        cfg["auto_restore"] = 1 if self.auto_restore_var.get() else 0
        cfg["auto_reconnect"] = 1 if self.auto_reconnect_var.get() else 0
        cfg["minimize_to_tray"] = 1 if self.minimize_to_tray_var.get() else 0
        cfg["autostart"] = 1 if self.autostart_var.get() else 0
        cfg["saved_start_ts"] = int(self.saved_start_ts)
        cfg["saved_end_ts"] = int(self.saved_end_ts)
        cfg["presets"] = copy.deepcopy(self.presets)
        cfg["active_preset"] = (
            self.active_preset if self._find_preset(self.active_preset) is not None else ""
        )
        return cfg

    def _save_current_config(self) -> None:
        cfg = self._collect_config()
        try:
            save_config(cfg, self.config_path)
            self.config = cfg
        except OSError as exc:
            self.log(f"Не удалось сохранить config.json: {exc}", "warn")

    def _on_save(self) -> None:
        if self.busy:
            return
        self._cancel_autosave()
        self._save_current_config()
        self.log(
            "Настройки сохранены в config.json — при следующем запуске всё останется на месте.",
            "ok",
        )

    # --- действия ---
    def _submit(self, action: str, data: dict) -> None:
        if self.busy:
            return
        self._set_busy(True, pending_action=action)
        self._update_countdown_state()
        self.worker.submit(action, data)

    def _on_open_portal(self) -> None:
        webbrowser.open(DEV_PORTAL_URL)
        self.log("Открыт Discord Developer Portal в браузере.", "info")

    def _on_connect(self) -> None:
        if self.busy:
            return
        self._wake_from_autostart()
        try:
            client_id = validate_application_id(self._var("application_id").get())
        except ValidationError as exc:
            self._set_connected_status("Ошибка в Application ID", C_RED)
            self.log(str(exc), "error")
            return
        self._save_current_config()
        self.log("Проверяю подключение к Discord…", "info")
        self._submit("connect", {"client_id": client_id})

    def _on_update(self) -> None:
        if self.busy:
            return
        self._wake_from_autostart()
        cfg = self._collect_config()
        try:
            client_id, kwargs = build_activity_kwargs(cfg)
        except ValidationError as exc:
            self._set_connected_status("Ошибка в данных", C_RED)
            self.log(str(exc), "error")
            return
        # Запоминаем таймстемпы и наличие кнопок, чтобы восстановить статус после перезапуска.
        self.saved_start_ts = int(kwargs.get("start", 0) or 0)
        self.saved_end_ts = int(kwargs.get("end", 0) or 0)
        self._pending_buttons = bool(kwargs.get("buttons"))
        self._pending_status = {"client_id": client_id, "kwargs": kwargs}
        self._cancel_autosave()
        self._save_current_config()
        self._update_preview_timer()
        self.log("Отправляю статус в Discord…", "info")
        self._submit("update", {"client_id": client_id, "kwargs": kwargs})

    def _build_kwargs_for_restore(
        self, cfg: dict[str, object]
    ) -> tuple[str, dict[str, object]]:
        client_id, kwargs = build_activity_kwargs(cfg)
        try:
            mode = int(cfg.get("timer_mode", 0))
        except (TypeError, ValueError):
            mode = 0
        now = int(time.time())
        if mode == 1 and self.saved_start_ts > 0:
            # Счётчик «прошедшее время» продолжает идти с прежнего старта.
            kwargs["start"] = self.saved_start_ts
        elif mode == 2 and self.saved_end_ts > now:
            # Обратный отсчёт продолжает идти до прежнего дедлайна, если он ещё не прошёл.
            kwargs["end"] = self.saved_end_ts
        return client_id, kwargs

    def _run_auto_restore(self) -> None:
        self._auto_restore_job = None
        self._auto_restore_if_enabled()

    def _submit_saved_status(self, log_message: str) -> bool:
        """Отправляет сохранённый статус (с учётом таймеров). True — отправка запущена."""
        if self._closing or self.busy:
            return False
        cfg = self._collect_config()
        try:
            client_id, kwargs = self._build_kwargs_for_restore(cfg)
        except ValidationError as exc:
            self.log(f"Сохранённый статус не отправлен: {exc}", "warn")
            return False
        self.saved_start_ts = int(kwargs.get("start", 0) or 0)
        self.saved_end_ts = int(kwargs.get("end", 0) or 0)
        self._pending_buttons = bool(kwargs.get("buttons"))
        self._pending_status = {"client_id": client_id, "kwargs": kwargs}
        self._cancel_autosave()
        self._save_current_config()
        self._update_preview_timer()
        self.log(log_message, "info")
        self._submit("update", {"client_id": client_id, "kwargs": kwargs})
        return True

    def _auto_restore_if_enabled(self) -> None:
        if self._closing or self.busy or self._asleep:
            return
        if not self.auto_restore_var.get():
            return
        if not str(self._var("application_id").get()).strip():
            return
        self._submit_saved_status("Автоматически восстанавливаю сохранённый статус…")

    def _on_enable_from_tray(self) -> None:
        """Пункт трея «Включить»: выводит программу из режима ожидания автозапуска."""
        if self._closing:
            return
        self._wake_from_autostart()
        if self.busy:
            self.log("Дождитесь завершения текущей операции.", "info")
            return
        if not str(self._var("application_id").get()).strip():
            self.log(
                "Не указан Application ID — откройте окно, заполните настройки и нажмите "
                "«Обновить статус».",
                "warn",
            )
            self._set_connected_status("Не подключено", C_DIM)
            self._show_window()
            return
        if not self._submit_saved_status("Включено из трея — отправляю сохранённый статус…"):
            # Сохранённые данные не прошли проверку — показываем окно, чтобы их исправить.
            if not self._closing and not self.busy:
                self._set_connected_status("Ошибка в данных", C_RED)
                self._show_window()

    def _on_clear(self) -> None:
        if self.busy:
            return
        self._wake_from_autostart()
        try:
            client_id = validate_application_id(self._var("application_id").get())
        except ValidationError as exc:
            self._set_connected_status("Ошибка в Application ID", C_RED)
            self.log(str(exc), "error")
            return
        self._active_status = None
        self._pending_status = None
        self._cancel_heartbeat()
        self._reconnect_waiting = False
        self._cancel_autosave()
        self._save_current_config()
        self._submit("clear", {"client_id": client_id})

    def _on_disconnect(self) -> None:
        if self.busy:
            return
        self._wake_from_autostart()
        self._active_status = None
        self._pending_status = None
        self._cancel_heartbeat()
        self._reconnect_waiting = False
        self._submit("disconnect", {})

    # --- автопереподключение (heartbeat) ---
    def _schedule_heartbeat(self, delay_ms: int | None = None) -> None:
        if self._closing or not self.auto_reconnect_var.get():
            return
        if self._active_status is None:
            return
        if delay_ms is None:
            delay_ms = HEARTBEAT_OK_MS
        if self._heartbeat_job is not None:
            try:
                self.root.after_cancel(self._heartbeat_job)
            except tk.TclError:
                pass
        self._heartbeat_job = self.root.after(delay_ms, self._heartbeat_tick)

    def _cancel_heartbeat(self) -> None:
        if self._heartbeat_job is not None:
            try:
                self.root.after_cancel(self._heartbeat_job)
            except tk.TclError:
                pass
            self._heartbeat_job = None

    def _heartbeat_tick(self) -> None:
        self._heartbeat_job = None
        if self._closing:
            return
        if not self.auto_reconnect_var.get() or self._active_status is None:
            return
        if self._heartbeat_inflight:
            return
        if self.busy:
            self._schedule_heartbeat(2000)
            return
        status = self._active_status
        payload = {
            "client_id": status["client_id"],
            "kwargs": copy.deepcopy(status["kwargs"]),
        }
        self._heartbeat_inflight = True
        self.worker.submit("heartbeat", payload)

    # --- результаты из фонового потока ---
    def _poll_results(self) -> None:
        self._poll_job = None
        try:
            while True:
                action, ok, message, kind = self.results.get_nowait()
                self._handle_result(action, ok, message, kind)
        except queue.Empty:
            pass
        while not self._closing:
            try:
                task = self._ui_tasks.get_nowait()
            except queue.Empty:
                break
            try:
                task()
            except Exception as exc:  # noqa: BLE001
                self.log(f"Ошибка действия из трея: {exc}", "error")
        if not self._closing:
            self._poll_job = self.root.after(50, self._poll_results)

    def _handle_result(self, action: str, ok: bool, message: str, kind: str) -> None:
        if action == "shutdown":
            return
        if action == "heartbeat":
            self._handle_heartbeat_result(ok, message, kind)
            return

        self._set_busy(False)
        self._update_countdown_state()

        pending_status: dict[str, object] | None = None
        if action == "update":
            pending_status = self._pending_status
            self._pending_status = None

        if ok:
            if action in ("connect", "update"):
                self.connected = True
                self._reconnect_waiting = False
                self._set_connected_status("Подключено", C_GREEN)
                if action == "update" and pending_status is not None:
                    self._active_status = pending_status
                    self._schedule_heartbeat()
            elif action == "disconnect":
                self.connected = False
                self._set_connected_status("Не подключено", C_DIM)
            self.log(message, "ok")
            if action == "update" and self._pending_buttons:
                self.log(
                    "Кнопки отправлены в карточку. Discord показывает их только другим пользователям — "
                    "со своего аккаунта вы их не увидите, проверьте со второго аккаунта или попросите друга.",
                    "info",
                )
            if action == "update":
                self._pending_buttons = False
            return

        self.log(message, "error")
        if action == "update":
            self._pending_buttons = False
        if (
            action == "update"
            and kind == "connection"
            and pending_status is not None
            and self.auto_reconnect_var.get()
        ):
            self._active_status = pending_status
            self.connected = False
            self.log(
                "Автопереподключение повторит отправку, когда Discord будет доступен.",
                "info",
            )
            self._set_connected_status("Ожидание Discord…", C_YELLOW)
            self._schedule_heartbeat(HEARTBEAT_RETRY_MS)
        elif kind == "rejected":
            if action == "update":
                self._active_status = None
                self._cancel_heartbeat()
            # Соединение живое, Discord просто не принял поля активности.
            self.connected = True
            self._set_connected_status("Подключено — активность отклонена", C_YELLOW)
        else:
            if action == "update":
                self._active_status = None
                self._cancel_heartbeat()
            self.connected = False
            self._set_connected_status("Не подключено", C_RED)

    def _handle_heartbeat_result(self, ok: bool, message: str, kind: str) -> None:
        self._heartbeat_inflight = False
        if self._closing or self._active_status is None:
            return
        if ok:
            was_waiting = self._reconnect_waiting
            self._reconnect_waiting = False
            self.connected = True
            self._set_connected_status("Подключено", C_GREEN)
            if message:
                self.log(message, "ok")
            elif was_waiting:
                self.log("Соединение с Discord восстановлено — статус снова активен.", "ok")
            self._schedule_heartbeat()
            return
        if kind in ("rejected", "invalid"):
            self._active_status = None
            self._cancel_heartbeat()
            self._reconnect_waiting = False
            self.log(message, "error")
            if kind == "rejected":
                self.connected = True
                self._set_connected_status("Подключено — активность отклонена", C_YELLOW)
            else:
                self.connected = False
                self._set_connected_status("Не подключено", C_RED)
            return
        if not self.auto_reconnect_var.get():
            self._reconnect_waiting = False
            self.connected = False
            self._set_connected_status("Не подключено", C_RED)
            self.log(message, "error")
            return
        if not self._reconnect_waiting:
            self._reconnect_waiting = True
            self.log(
                "Discord недоступен. Жду запуск Discord — переподключусь автоматически…",
                "warn",
            )
        self.connected = False
        self._set_connected_status("Ожидание Discord…", C_YELLOW)
        self._schedule_heartbeat(HEARTBEAT_RETRY_MS)

    # --- системный трей ---
    def _init_tray(self) -> None:
        if not self.enable_tray:
            return
        if not TRAY_AVAILABLE:
            self.log(
                "pystray/Pillow не установлены — сворачивание в трей недоступно. "
                "Выполните: python -m pip install -r requirements.txt",
                "warn",
            )
            return
        try:
            image = None
            for path in (ICON_PNG, ICON_ICO):
                if path.exists():
                    with PILImage.open(path) as im:
                        image = im.copy()
                    break
            if image is None:
                image = PILImage.new("RGBA", (64, 64), (88, 101, 242, 255))
            menu = self._build_tray_menu()
            icon = pystray.Icon("discord_rich_presence", image, "Rich Presence", menu)
            icon.run_detached()
            self._tray_icon = icon
            self._update_tray_title(self._status_text)
        except Exception as exc:  # noqa: BLE001
            self._tray_icon = None
            self.log(f"Не удалось создать иконку в трее: {exc}", "warn")

    def _build_tray_menu(self):
        """Меню трея: в режиме ожидания автозапуска первым пунктом идёт «Включить»."""
        if self._asleep:
            return pystray.Menu(
                pystray.MenuItem(
                    "Включить",
                    lambda _icon, _item: self._post_ui(self._on_enable_from_tray),
                    default=True,
                ),
                pystray.MenuItem(
                    "Открыть окно",
                    lambda _icon, _item: self._post_ui(self._show_window),
                ),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(
                    "Выход", lambda _icon, _item: self._post_ui(self._on_close)
                ),
            )
        return pystray.Menu(
            pystray.MenuItem(
                "Открыть окно",
                lambda _icon, _item: self._post_ui(self._show_window),
                default=True,
            ),
            pystray.MenuItem(
                "Обновить статус",
                lambda _icon, _item: self._post_ui(self._on_update),
            ),
            pystray.MenuItem(
                "Очистить статус",
                lambda _icon, _item: self._post_ui(self._on_clear),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                "Выход", lambda _icon, _item: self._post_ui(self._on_close)
            ),
        )

    def _refresh_tray_menu(self) -> None:
        icon = self._tray_icon
        if icon is None:
            return
        try:
            icon.menu = self._build_tray_menu()
        except Exception:
            pass

    def _enter_autostart_idle(self) -> None:
        """Запуск по автозапуску: окно спрятано, статус не отправляется, ждём «Включить»."""
        self._asleep = True
        try:
            self.root.withdraw()
        except tk.TclError:
            pass
        self._refresh_tray_menu()
        self._set_connected_status("Выключено (автозапуск)", C_DIM)
        self.log(
            "Автозапуск: программа свёрнута в трей и пока не отправляет статус. "
            "Нажмите на иконку в трее и выберите «Включить».",
            "info",
        )

    def _wake_from_autostart(self) -> None:
        if not self._asleep:
            return
        self._asleep = False
        self._refresh_tray_menu()

    def _post_ui(self, callback) -> None:
        """Безопасно передаёт действие из потока трея в главный поток Tk."""
        self._ui_tasks.put(callback)

    def _update_tray_title(self, status_text: str) -> None:
        icon = self._tray_icon
        if icon is None:
            return
        try:
            icon.title = f"Rich Presence — {status_text}"
        except Exception:
            pass

    def _hide_to_tray(self, *, notify: bool = True) -> bool:
        icon = self._tray_icon
        if icon is None:
            return False
        self._cancel_autosave()
        self._save_current_config()
        try:
            self.root.withdraw()
        except tk.TclError:
            return False
        if notify:
            try:
                icon.notify(
                    "Приложение свёрнуто в трей. Двойной клик по иконке — открыть окно.",
                    "Rich Presence",
                )
            except Exception:
                pass
        if self._asleep:
            self.log(
                "Окно свёрнуто в трей. Программа ждёт команды «Включить» в меню трея.",
                "info",
            )
        else:
            self.log(
                "Окно свёрнуто в трей. Статус продолжает работать, автопереподключение активно.",
                "info",
            )
        return True

    def _on_hide_to_tray(self) -> None:
        if not self._hide_to_tray():
            self.log(
                "Системный трей недоступен: установите pystray и Pillow "
                "(python -m pip install -r requirements.txt).",
                "warn",
            )

    def _drop_topmost(self) -> None:
        self._topmost_job = None
        if self._closing:
            return
        try:
            self.root.attributes("-topmost", False)
        except tk.TclError:
            pass

    def _show_window(self) -> None:
        if self._closing:
            return
        try:
            self.root.deiconify()
            self.root.state("normal")
            self.root.lift()
            self.root.attributes("-topmost", True)
            if self._topmost_job is not None:
                try:
                    self.root.after_cancel(self._topmost_job)
                except tk.TclError:
                    pass
            self._topmost_job = self.root.after(150, self._drop_topmost)
            self.root.focus_force()
        except tk.TclError:
            pass

    def _on_close_window(self) -> None:
        if self._closing:
            return
        if self.minimize_to_tray_var.get() and self._tray_icon is not None:
            self._hide_to_tray()
        else:
            self._on_close()

    def _on_window_unmap(self, event: tk.Event) -> None:
        """Сворачивание окна кнопкой «—» тоже прячет его в трей (если есть трей)."""
        if self._closing or getattr(event, "widget", None) is not self.root:
            return
        if self._tray_icon is None or not self.minimize_to_tray_var.get():
            return
        try:
            state = self.root.state()
        except tk.TclError:
            return
        if state == "iconic":
            self._hide_to_tray()

    # --- закрытие ---
    def _on_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._cancel_autosave()
        for attr in (
            "_poll_job",
            "_auto_restore_job",
            "_heartbeat_job",
            "_clock_job",
            "_topmost_job",
        ):
            job = getattr(self, attr)
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except tk.TclError:
                    pass
                setattr(self, attr, None)
        self._save_current_config()
        icon = self._tray_icon
        self._tray_icon = None
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                pass
        try:
            self.worker.stop(timeout=3.0)
        except Exception:
            pass
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def main() -> None:
    start_in_tray = AUTOSTART_FLAG in sys.argv[1:]
    root = tk.Tk()
    if start_in_tray:
        # Прячем окно до создания интерфейса, чтобы при автозапуске не мелькало окно.
        # Если трей окажется недоступен, RichPresenceApp сам покажет окно обратно.
        root.withdraw()
    app = RichPresenceApp(root, start_in_tray=start_in_tray)
    if not app._asleep:
        app.log(
            "Готово. Укажите Application ID и нажмите «Проверить подключение» или сразу «Обновить статус».",
            "info",
        )
        if app._tray_icon is not None:
            app.log(
                "Иконка в трее активна: окно можно закрыть или свернуть — программа продолжит работать.",
                "info",
            )
    try:
        root.mainloop()
    finally:
        if not app._closing:
            app._on_close()


if __name__ == "__main__":
    main()
