"""Direcciones de repositorio sin el usuario ni la clave que lleven (FV-21).

Una copiada de un clon puede ser `https://usuario:clave@github.com/…`. Foundry la guarda sin ellos
(`strip_url_credentials`, FV-20) y aquí se aplican las mismas reglas: así la clave no sale de este
equipo, no se le enseña al agente y se reconoce la dirección que ya estaba enlazada.
"""

from __future__ import annotations

import re
from typing import Any

_URL = re.compile(r"([a-z][a-z0-9+.-]*)://(.*)", re.I | re.S)
_SERVIDOR = re.compile(r"([^/?#]*)(.*)", re.S)
_HOST_Y_PUERTO = re.compile(r"(?:\[[^\]]*\]|[^:\[\]]*)(?::(\d{1,5}))?")
_EN_UN_TEXTO = re.compile(r"[a-z][a-z0-9+.-]*://\S+", re.I)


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
    nota en que el «puerto» no es un puerto. No se sabe a ciencia cierta dónde acaba."""
    partes = _partes(url)
    if partes is None:
        return False
    esquema, usuario, host, resto = partes
    if "@" not in resto or (esquema.endswith("ssh") and usuario):
        return False  # `ssh://git@servidor:equipo/repo` se escribe así
    m = _HOST_Y_PUERTO.fullmatch(host)
    return m is None or int(m.group(1) or 0) > 65535


def sin_clave(url: str) -> str:
    """La dirección, limpia. En `ssh` se conserva el usuario, que hace falta para conectar. Si la clave
    corta la dirección, el servidor es lo que sigue a la `@`; con varias no se sabe, y se oculta
    (`https://…`) en vez de adivinarla. Lo que no es una dirección vuelve como estaba."""
    partes = _partes(url)
    if partes is None:
        return url
    esquema, usuario, host, resto = partes
    if clave_cortada(url):
        usuario, host, resto = host, "", resto.partition("@")[2]
        if "@" in resto:
            return f"{esquema}://…"
    nombre = usuario.partition(":")[0] if esquema.endswith("ssh") else ""
    return f"{esquema}://{f'{nombre}@' if nombre else ''}{host}{resto}"


def datos_sin_clave(value: Any) -> Any:
    """Lo mismo con cada dirección que haya dentro de un JSON, también en mitad de un texto: un paso
    del checklist es «[x] https://…»."""
    if isinstance(value, str):
        return _EN_UN_TEXTO.sub(lambda m: sin_clave(m.group()), sin_clave(value))
    if isinstance(value, dict):
        return {k: datos_sin_clave(v) for k, v in value.items()}
    if isinstance(value, list):
        return [datos_sin_clave(v) for v in value]
    return value
