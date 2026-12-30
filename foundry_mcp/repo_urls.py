"""Direcciones de repositorio sin el usuario ni la clave que lleven (FV-21).

Una copiada de un clon puede ser `https://usuario:clave@github.com/…`. Foundry la guarda sin ellos
(`strip_url_credentials`, FV-20) y aquí se aplican las mismas reglas: así la clave no sale de este
equipo, no se le enseña al agente y se reconoce la dirección que ya estaba enlazada.
"""

from __future__ import annotations

import re
from typing import Any

_URL = re.compile(r"([a-z][a-z0-9+.-]*)://(.*)", re.I | re.S)
_SERVIDOR = re.compile(r"([^/?#\s]*)(.*)", re.S)
_HOST_Y_PUERTO = re.compile(r"(\[[^\]]*\]|[^:\[\]]*)(:\d*)?")


def _partes(url: str) -> tuple[str, str, str, str] | None:
    """(esquema, usuario y clave, servidor, lo demás). None si no es una dirección."""
    m = _URL.fullmatch(url.strip())
    s = _SERVIDOR.fullmatch(m.group(2)) if m is not None else None
    if m is None or s is None:
        return None
    usuario, _, host = s.group(1).rpartition("@")
    return m.group(1).lower(), usuario, host, s.group(2)


def clave_cortada(url: str) -> bool:
    """¿Lleva una clave con `/`, `?` o `#` sin codificar, que corta la dirección antes de la `@`? Se
    nota en que el «puerto» no es un número. No se sabe a ciencia cierta dónde acaba."""
    partes = _partes(url)
    if partes is None:
        return False
    esquema, usuario, host, resto = partes
    if esquema.endswith("ssh") and usuario:  # `ssh://git@servidor:equipo/repo` se escribe así
        return False
    return "@" in resto and _HOST_Y_PUERTO.fullmatch(host) is None


def sin_clave(url: str) -> str:
    """La dirección, limpia. En `ssh` se conserva el usuario, que hace falta para conectar. Si la clave
    está cortada, se quita hasta la última `@`: puede sobrar algo, pero la clave no queda. Lo que no
    es una dirección vuelve como estaba."""
    partes = _partes(url)
    if partes is None:
        return url
    esquema, usuario, host, resto = partes
    if clave_cortada(url):
        usuario = host
        host, resto = "", resto.rpartition("@")[2]
    nombre = usuario.partition(":")[0] if esquema.endswith("ssh") else ""
    return f"{esquema}://{f'{nombre}@' if nombre else ''}{host}{resto}"


def datos_sin_clave(value: Any) -> Any:
    """Lo mismo con cada dirección que haya dentro de un JSON. Una suelta en mitad de un texto no se
    toca: eso lo escribió alguien."""
    if isinstance(value, str):
        return sin_clave(value)
    if isinstance(value, dict):
        return {k: datos_sin_clave(v) for k, v in value.items()}
    if isinstance(value, list):
        return [datos_sin_clave(v) for v in value]
    return value
