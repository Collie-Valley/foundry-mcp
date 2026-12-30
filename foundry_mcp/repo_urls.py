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
_HOST_Y_PUERTO = re.compile(r"(?:\[[^\]]*\]|[^:\[\]]*)(?::([0-9]{1,5}))?")
# Dentro de un texto acaba en el primer espacio, donde empieza otra, en su paréntesis si es un enlace de
# Markdown, o en una coma si detrás hay una `@` pero no unos dos puntos y otra: sin ellos no hay clave
# («https://ci.pe,ok,ana@casa.pe»).
_INICIO = r"[a-z][a-z0-9+.-]{0,20}://"
_EN_UN_TEXTO = re.compile(
    rf"{_INICIO}[^\s/?#@:,;|]+(?=[,;|][^\s:@]*@(?![^\s:]*:(?!//)[^\s@]*@))"
    rf"|(?<=\(){_INICIO}(?:(?!{_INICIO})[^\s)])+"
    rf"|{_INICIO}(?:(?!{_INICIO})\S)+",
    re.I,
)
OCULTA = "://…"


def _partes(url: str) -> tuple[str, str, str, str] | None:
    """(esquema, usuario y clave, servidor, lo demás). None si no es una dirección."""
    m = _URL.fullmatch(url.strip())
    s = _SERVIDOR.fullmatch(m.group(2)) if m is not None else None
    if m is None or s is None:
        return None
    usuario, _, host = s.group(1).rpartition("@")
    return m.group(1).lower(), usuario, host, s.group(2)


def clave_cortada(url: str) -> bool:
    """¿Puede llevar una clave con `/`, `?` o `#` sin codificar, que corta la dirección antes de la `@`?
    Se nota en que hay otra `@` detrás y, delante, ya una clave o un «puerto» que no lo es. No se sabe
    a ciencia cierta dónde acaba."""
    partes = _partes(url)
    if partes is None:
        return False
    _, usuario, host, resto = partes
    if "@" not in resto:
        return False
    m = _HOST_Y_PUERTO.fullmatch(host)
    return ":" in usuario or m is None or int(m.group(1) or 0) > 65535


def sin_clave(url: str) -> str:
    """La dirección, limpia. En `ssh` se conserva el usuario, que hace falta para conectar. Si la clave
    corta la dirección, no se sabe dónde acaba y se oculta (`https://…`): adivinarlo podía hacerla
    pasar por otro repositorio. Lo que no es una dirección vuelve como estaba."""
    partes = _partes(url)
    if partes is None:
        return url
    esquema, usuario, host, resto = partes
    if clave_cortada(url):
        return f"{esquema}{OCULTA}"
    nombre = usuario.partition(":")[0] if esquema.endswith("ssh") else ""
    return f"{esquema}://{f'{nombre}@' if nombre else ''}{host}{resto}"


def _campo_de_url(nombre: str) -> bool:
    """`url`, `repo_url`, `REPO_URL` o `repoUrl`; no `curl`."""
    return nombre.lower() == "url" or nombre.lower().endswith("_url") or nombre.endswith("Url")


def datos_sin_clave(value: Any, *, es_url: bool = False) -> Any:
    """Lo mismo con cada dirección que haya dentro de un JSON. En un campo `url` o `*_url`, el valor
    entero es la dirección; en un texto, como un paso del checklist («[x] https://…»), cada una acaba
    en el primer espacio y lo demás no se toca."""
    if isinstance(value, str):
        if es_url:
            value = sin_clave(value)
        return _EN_UN_TEXTO.sub(lambda m: sin_clave(m.group()), value)
    if isinstance(value, dict):
        return {k: datos_sin_clave(v, es_url=_campo_de_url(str(k))) for k, v in value.items()}
    if isinstance(value, list):
        return [datos_sin_clave(v, es_url=es_url) for v in value]
    return value
