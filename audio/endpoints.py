"""Аудиоустройства Windows: default endpoint через COM и маппинг в sounddevice.

`IMMDeviceEnumerator` вызывается напрямую через ctypes, без pycaw. Индексы
sounddevice не сохраняются: после переподключения USB/BT они сдвигаются,
поэтому каждый `open()` резолвит устройство заново по имени и host API.

COM-ошибки не пробрасываются наружу: `default_capture_endpoint_name` вернёт
None, и вызывающий код откатится на default-устройство sounddevice.
"""
from __future__ import annotations

import ctypes
import logging
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

logger = logging.getLogger(__name__)

ROLE_COMMUNICATIONS = "communications"
ROLE_CONSOLE = "console"
ROLE_DEFAULT = "default"
ROLE_EXPLICIT = "explicit"

_ROLE_TO_EROLE = {ROLE_CONSOLE: 0, ROLE_COMMUNICATIONS: 2}
_EDATAFLOW_CAPTURE = 1
_CLSCTX_ALL = 23
_COINIT_MULTITHREADED = 0x0
_STGM_READ = 0
_VT_LPWSTR = 31
_RPC_E_CHANGED_MODE = ctypes.c_long(0x80010106).value

_CLSID_MMDEVICE_ENUMERATOR = "BCDE0395-E52F-467C-8E3D-C4579291692E"
_IID_IMMDEVICE_ENUMERATOR = "A95664D2-9614-4F35-A746-DE8DB63617E6"
_PKEY_DEVICE_FRIENDLY_NAME = ("A45C254E-DF1C-4EFD-8020-67D146A850E0", 14)


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_ulong),
        ("Data2", ctypes.c_ushort),
        ("Data3", ctypes.c_ushort),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class PROPERTYKEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", ctypes.c_ulong)]


class PROPVARIANT(ctypes.Structure):
    """Достаточно для VT_LPWSTR; размер совпадает с WinAPI (16/24 байта)."""

    _fields_ = [
        ("vt", ctypes.c_ushort),
        ("wReserved1", ctypes.c_ushort),
        ("wReserved2", ctypes.c_ushort),
        ("wReserved3", ctypes.c_ushort),
        ("pwszVal", ctypes.c_wchar_p),
        ("_padding", ctypes.c_void_p),
    ]


def _guid(text: str) -> GUID:
    return GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


CLSID_MMDEVICE_ENUMERATOR = _guid(_CLSID_MMDEVICE_ENUMERATOR)
IID_IMMDEVICE_ENUMERATOR = _guid(_IID_IMMDEVICE_ENUMERATOR)
PKEY_DEVICE_FRIENDLY_NAME = PROPERTYKEY(
    fmtid=_guid(_PKEY_DEVICE_FRIENDLY_NAME[0]),
    pid=_PKEY_DEVICE_FRIENDLY_NAME[1],
)


@dataclass(frozen=True)
class InputDevice:
    """Выбранное входное устройство; индекс не храним — он сдвигается."""

    name: Optional[str]
    hostapi: Optional[str]
    role: str

    @property
    def query(self) -> Optional[str]:
        """Строка для sounddevice: `имя, host API` (иначе имя неоднозначно)."""
        if self.name and self.hostapi:
            return f"{self.name}, {self.hostapi}"
        return self.name


def _vfunc(ptr, index: int, restype, *argtypes):
    """Достать метод COM-объекта из vtable."""
    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    prototype = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return prototype(vtable[index])


def _format_hr(hr: int) -> str:
    return f"0x{hr & 0xFFFFFFFF:08X}"


class _ComEndpoints:
    """Тонкая обёртка над IMMDeviceEnumerator/IMMDevice/IPropertyStore."""

    def __init__(self) -> None:
        self._ole32 = ctypes.WinDLL("ole32")
        self._ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
        self._ole32.CoInitializeEx.restype = ctypes.c_long
        self._ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(GUID),
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        self._ole32.CoCreateInstance.restype = ctypes.c_long
        self._ole32.CoUninitialize.argtypes = []
        self._ole32.CoUninitialize.restype = None
        self._ole32.PropVariantClear.argtypes = [ctypes.POINTER(PROPVARIANT)]
        self._ole32.PropVariantClear.restype = ctypes.c_long

        self._co_initialized = False
        self._enumerator = ctypes.c_void_p()
        self._prepare()

    # ------------------------------------------------------------------ #
    # Инициализация / освобождение
    # ------------------------------------------------------------------ #

    def _prepare(self) -> None:
        hr = self._ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
        if hr in (0, 1):
            self._co_initialized = True
        elif hr != _RPC_E_CHANGED_MODE:
            raise OSError(f"CoInitializeEx failed hr={_format_hr(hr)}")

        enumerator = ctypes.c_void_p()
        hr = self._ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDEVICE_ENUMERATOR),
            None,
            _CLSCTX_ALL,
            ctypes.byref(IID_IMMDEVICE_ENUMERATOR),
            ctypes.byref(enumerator),
        )
        if hr < 0 or not enumerator.value:
            self.close()
            raise OSError(f"CoCreateInstance(MMDeviceEnumerator) hr={_format_hr(hr)}")
        self._enumerator = enumerator

    def close(self) -> None:
        if self._enumerator and self._enumerator.value:
            try:
                _vfunc(self._enumerator, 2, ctypes.c_ulong)(self._enumerator)
            except Exception:  # pragma: no cover — освобождение best-effort
                pass
            self._enumerator = ctypes.c_void_p()
        if self._co_initialized:
            try:
                self._ole32.CoUninitialize()
            finally:
                self._co_initialized = False

    def __enter__(self) -> "_ComEndpoints":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    # ------------------------------------------------------------------ #
    # Данные
    # ------------------------------------------------------------------ #

    def default_capture_name(self, role: str) -> Optional[str]:
        """Friendly name устройства ввода по умолчанию для роли."""
        if role not in _ROLE_TO_EROLE:
            raise ValueError(f"unknown endpoint role: {role}")
        device = ctypes.c_void_p()
        hr = _vfunc(
            self._enumerator,
            4,
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
        )(
            self._enumerator,
            _EDATAFLOW_CAPTURE,
            _ROLE_TO_EROLE[role],
            ctypes.byref(device),
        )
        if hr < 0 or not device.value:
            raise OSError(f"GetDefaultAudioEndpoint hr={_format_hr(hr)}")
        try:
            return self._friendly_name(device)
        finally:
            try:
                _vfunc(device, 2, ctypes.c_ulong)(device)
            except Exception:  # pragma: no cover
                pass

    def _friendly_name(self, device) -> Optional[str]:
        store = ctypes.c_void_p()
        hr = _vfunc(
            device,
            4,
            ctypes.c_long,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_void_p),
        )(device, _STGM_READ, ctypes.byref(store))
        if hr < 0 or not store.value:
            raise OSError(f"OpenPropertyStore hr={_format_hr(hr)}")
        try:
            value = PROPVARIANT()
            hr = _vfunc(
                store,
                5,
                ctypes.c_long,
                ctypes.POINTER(PROPERTYKEY),
                ctypes.POINTER(PROPVARIANT),
            )(store, ctypes.byref(PKEY_DEVICE_FRIENDLY_NAME), ctypes.byref(value))
            if hr < 0:
                return None
            try:
                if value.vt == _VT_LPWSTR and value.pwszVal:
                    return str(value.pwszVal)
                return None
            finally:
                self._ole32.PropVariantClear(ctypes.byref(value))
        finally:
            try:
                _vfunc(store, 2, ctypes.c_ulong)(store)
            except Exception:  # pragma: no cover
                pass


def default_capture_endpoint_name(role: str) -> Optional[str]:
    """Имя default-устройства ввода для `communications`/`console`.

    Любая ошибка COM превращается в None: приложение продолжает работать с
    default-устройством sounddevice.
    """
    if role not in _ROLE_TO_EROLE:
        raise ValueError(f"unknown endpoint role: {role}")
    try:
        with _ComEndpoints() as endpoints:
            return endpoints.default_capture_name(role)
    except Exception as exc:  # noqa: BLE001 — COM может падать по-разному
        logger.debug(
            "audio_endpoint_com_failed role=%s error=%s", role, type(exc).__name__
        )
        return None


# ---------------------------------------------------------------------- #
# Маппинг в sounddevice
# ---------------------------------------------------------------------- #


def _sounddevice():
    try:
        import sounddevice as sd

        return sd
    except Exception:  # pragma: no cover — окружение без sounddevice
        return None


def _load_devices(devices, hostapis) -> tuple[list, list]:
    if devices is not None and hostapis is not None:
        return list(devices), list(hostapis)
    sd = _sounddevice()
    if sd is None:
        return list(devices or []), list(hostapis or [])
    try:
        loaded_devices = list(devices) if devices is not None else list(sd.query_devices())
        loaded_hostapis = (
            list(hostapis) if hostapis is not None else list(sd.query_hostapis())
        )
        return loaded_devices, loaded_hostapis
    except Exception as exc:  # noqa: BLE001
        logger.warning("audio_device_query_failed error=%s", type(exc).__name__)
        return list(devices or []), list(hostapis or [])


def _normalize(text) -> str:
    return " ".join(str(text or "").split()).casefold()


def _hostapi_name(index, hostapis) -> str:
    try:
        entry = hostapis[int(index)]
    except (IndexError, KeyError, TypeError, ValueError):
        return ""
    if isinstance(entry, dict):
        return str(entry.get("name", ""))
    return str(getattr(entry, "name", ""))


def find_input_device(
    name: str,
    hostapi: Optional[str] = None,
    *,
    devices=None,
    hostapis=None,
) -> Optional[InputDevice]:
    """Найти input-устройство sounddevice по имени и (опционально) host API.

    Индексы не используются для выбора: список перебирается по данным, поэтому
    сдвиг индексов после переподключения USB/BT не ломает поиск. Если подходят
    несколько кандидатов, берётся первый input.
    """
    if not isinstance(name, str) or not name.strip():
        return None
    devices, hostapis = _load_devices(devices, hostapis)
    target = _normalize(name)
    host_target = _normalize(hostapi) if hostapi else None

    for device in devices:
        if not isinstance(device, dict):
            continue
        if int(device.get("max_input_channels", 0) or 0) <= 0:
            continue
        if _normalize(device.get("name")) != target:
            continue
        api_name = _hostapi_name(device.get("hostapi"), hostapis)
        if host_target and _normalize(api_name) != host_target:
            continue
        resolved_api = api_name or None
        return InputDevice(
            name=str(device.get("name") or name),
            hostapi=resolved_api,
            role="",
        )
    return None


def _safe_endpoint(lookup: Callable[[str], Optional[str]], role: str) -> Optional[str]:
    try:
        value = lookup(role)
    except Exception as exc:  # noqa: BLE001 — COM/тесты могут падать
        logger.debug(
            "audio_endpoint_lookup_failed role=%s error=%s", role, type(exc).__name__
        )
        return None
    if isinstance(value, str) and value.strip():
        return value
    return None


def resolve_input_device(
    config: dict,
    *,
    endpoint_lookup: Optional[Callable[[str], Optional[str]]] = None,
    devices=None,
    hostapis=None,
) -> InputDevice:
    """Выбрать входное устройство: explicit → communications → console → default.

    `endpoint_lookup` и списки устройств инжектируются в тестах; в приложении
    используется COM и реальные списки sounddevice. Каждый вызов — свежий
    резолв, никакие индексы между сессиями не сохраняются.
    """
    audio = {}
    if isinstance(config, dict):
        candidate = config.get("audio")
        if isinstance(candidate, dict):
            audio = candidate

    explicit = audio.get("device")
    explicit_hostapi = audio.get("device_hostapi")
    prefer_communications = bool(audio.get("prefer_communication_device", True))

    if isinstance(explicit, str) and explicit.strip():
        match = find_input_device(
            explicit, explicit_hostapi, devices=devices, hostapis=hostapis
        )
        if match is not None:
            return InputDevice(match.name, match.hostapi, ROLE_EXPLICIT)
        logger.warning(
            "audio_device_explicit_not_found name=%s hostapi=%s",
            explicit,
            explicit_hostapi or "any",
        )

    lookup = endpoint_lookup or default_capture_endpoint_name
    roles = [ROLE_COMMUNICATIONS] if prefer_communications else []
    roles.append(ROLE_CONSOLE)
    for role in roles:
        endpoint_name = _safe_endpoint(lookup, role)
        if not endpoint_name:
            continue
        match = find_input_device(
            endpoint_name, None, devices=devices, hostapis=hostapis
        )
        if match is not None:
            return InputDevice(match.name, match.hostapi, role)
        logger.warning("audio_endpoint_unmapped role=%s", role)

    return InputDevice(name=None, hostapi=None, role=ROLE_DEFAULT)
