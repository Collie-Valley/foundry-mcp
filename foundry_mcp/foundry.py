"""Cliente REST de la API de Foundry para el MCP (login JWT + endpoints de tableros).

Mismo contrato público que usa el frontend. **La obtención del token es externa**: el servidor
inyecta un callback `reauth` (que la primera vez suele pedir credenciales a Claude Code por
elicitation). El cliente solo mantiene el token en memoria y reautentica una vez ante un 401.
La cuenta usada debe ser miembro (colaborador/dueño) de los espacios que quiera **mutar**.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any, cast
from urllib.parse import unquote

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from foundry_mcp.repo_urls import datos_sin_clave, sin_clave


class FoundryError(ToolError):
    """Error legible de la API (status + detalle). Se devuelve como error de la herramienta MCP.

    Hereda de `ToolError` a propósito: desde el SDK 2.x, cualquier otra excepción le llega al
    modelo solo como «Error executing tool …», sin el motivo (FNV-310). Y el motivo es justo lo que
    le deja corregirse: qué columnas hay, qué campo rechazó la API, por qué falta la sesión.

    `status` es el código HTTP cuando el error lo dio la API: deja contar un 403 con lo que
    significa en cada sitio (en la Consola no es un rol de Área, FNV-562).
    """

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


# Callback que devuelve un token FRESCO (interactivo o desde overrides de entorno).
Reauth = Callable[[], Awaitable[str]]

_agent_source: ContextVar[str | None] = ContextVar("foundry_agent_source", default=None)
_agent_model: ContextVar[str | None] = ContextVar("foundry_agent_model", default=None)


def set_agent_identity(source: str | None, model: str | None) -> None:
    """Fija la identidad declarada para la tarea async MCP actual.

    ContextVar evita mezclar agentes/modelos si el servidor atiende herramientas concurrentes.
    """

    _agent_source.set(source)
    _agent_model.set(model)


def is_access_token(token: str | None) -> bool:
    """¿Es un token de acceso de Tu cuenta (`fdy_…`, FV-10) y no el JWT de una sesión?"""
    return token is not None and token.startswith("fdy_")


def account_of(token: str | None) -> str | None:
    """De quién es una sesión, según su JWT (sin verificarlo: eso lo hace Foundry). None si no lo dice,
    como un token de acceso."""
    try:
        body = (token or "").split(".")[1]
        sub = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))).get("sub")
    except (IndexError, ValueError, AttributeError):
        return None
    return str(sub) if sub else None


def _bearer(token: str) -> dict[str, str]:
    """La cabecera de la sesión. Un token con un salto de línea, un espacio o una letra rara en medio
    está mal copiado: se dice aquí, sin enseñarlo, porque httpx lo escribiría entero en su error."""
    if not re.fullmatch(r"[!-~]+", token):
        raise FoundryError(
            "El token está mal copiado: lleva un espacio, un salto de línea o una letra que no va. "
            "Cópialo otra vez, entero, en `login` o en `FOUNDRY_TOKEN`."
        )
    return {"Authorization": f"Bearer {token}"}


class FoundryClient:
    """Envuelve la API v1 de Foundry. El token lo provee `reauth` (inyectado por el servidor)."""

    def __init__(self, base: str, *, timeout: float = 30.0) -> None:
        self._base = base.rstrip("/")
        self._c = httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10.0))
        self.token: str | None = None  # sesión en memoria (o sembrada del keyring por el servidor)
        self.reauth: Reauth | None = None  # lo fija el servidor en cada llamada (captura el ctx)

    # ── autenticación ────────────────────────────────────────────────────────
    async def obtain_token(self, email: str, password: str) -> str:
        """POST /auth/login → access_token. No fija estado (lo usa el flujo de reauth del servidor)."""
        r = await self._send("POST", "/auth/login", {}, json={"email": email, "password": password})
        if r.status_code == 401:
            raise FoundryError("Login rechazado (401): email o contraseña incorrectos.")
        if r.status_code >= 400:
            raise FoundryError(_error_message(r))
        token: str = r.json()["access_token"]
        return token

    async def whose_token(self, token: str) -> dict[str, Any]:
        """La cuenta de este token, si Foundry lo acepta. Lo pregunta sin tocar la sesión que haya ni
        reautenticar: así un token muerto no se guarda, ni queda tapado por otra sesión recordada."""
        r = await self._send("GET", "/me", _bearer(token))
        if r.status_code == 401:
            raise FoundryError(
                "Foundry no acepta ese token: se revocó, caducó o está mal copiado. No se ha guardado, y "
                "si ya había una sesión abierta, sigue siendo la misma.",
                status=401,
            )
        if r.status_code >= 400:
            message = _error_message(r, access_token=is_access_token(token))
            raise FoundryError(message, status=r.status_code)
        try:
            me = r.json()
        except ValueError:
            me = None
        if r.status_code != 200 or not isinstance(me, dict) or not me.get("id"):
            # Una redirección o una página de un intermediario: nadie ha dicho que el token valga.
            raise FoundryError(
                f"Foundry ({self._base}) no contestó como se esperaba y no se pudo comprobar la sesión. No "
                "se ha guardado nada."
            )
        return me

    async def _ensure_token(self) -> str:
        if self.token is None:
            if self.reauth is None:
                raise FoundryError("No hay sesión. Usa la herramienta `login` para iniciar sesión.")
            self.token = await self.reauth()
        return self.token

    async def _req(self, method: str, path: str, **kw: Any) -> httpx.Response:
        used = await self._ensure_token()
        headers = _bearer(used)
        source = _agent_source.get()
        model = _agent_model.get()
        if source:
            headers["X-Foundry-Agent-Source"] = source
        if model:
            headers["X-Foundry-Agent-Model"] = model
        r = await self._send(method, path, headers, **kw)
        if r.status_code == 401 and self.reauth is not None:  # token expirado/ inválido
            # El rechazado es `used`. Si otra llamada cambió la sesión mientras esta esperaba, reautenticar
            # pisaría la que alguien acaba de abrir (FV-21). Con la nueva solo se repite si es la misma
            # persona: la de otra cuenta, o la de quien antes usaba un token, puede poder más.
            if self.token is None or self.token == used:
                self.token = await self.reauth()  # interactivo si hace falta
            elif account_of(used) is None or account_of(used) != account_of(self.token):
                raise FoundryError(
                    "Foundry rechazó la sesión con la que se pidió esto, y mientras tanto se abrió otra. "
                    "No se ha hecho: si sigue haciendo falta, pídelo otra vez."
                )
            used = self.token
            headers |= _bearer(used)
            r = await self._send(method, path, headers, **kw)
        if r.status_code == 403 and path.startswith("/console") and is_access_token(used):
            raise FoundryError(
                "Las Novedades no se llevan con un token de acceso: la Consola solo admite tu sesión. "
                "Quita `FOUNDRY_TOKEN`, si lo usas, y entra con tu correo y tu contraseña (`login`).",
                status=403,
            )
        if r.status_code >= 400:
            message = _error_message(r, access_token=is_access_token(used))
            raise FoundryError(message, status=r.status_code)
        return r

    async def _send(self, method: str, path: str, headers: dict[str, str], **kw: Any) -> httpx.Response:
        """La petición en sí. Un fallo de red (sin conexión, timeout, DNS) se cuenta como lo que es:
        con el SDK 2.x, la excepción de httpx tal cual le llegaría al modelo como «Error executing
        tool», sin decir que Foundry no respondía."""
        try:
            return await self._c.request(method, f"{self._base}{path}", headers=headers, **kw)
        except httpx.TimeoutException as e:
            raise FoundryError(f"Foundry no respondió a tiempo ({self._base}): {e!r}.") from e
        except httpx.LocalProtocolError:
            pass  # su texto cita la cabecera que no vale, y podría ser el token: se cuenta fuera de aquí
        except httpx.HTTPError as e:
            raise FoundryError(f"No se pudo hablar con Foundry ({self._base}): {e!r}.") from e
        # Fuera del `except`, para que la excepción de httpx tampoco viaje en `__context__`.
        raise FoundryError(
            f"No se pudo preparar la petición a Foundry ({self._base}): lleva un dato que no puede viajar "
            "en una cabecera."
        )

    async def _json(self, method: str, path: str, **kw: Any) -> Any:
        r = await self._req(method, path, **kw)
        if r.status_code == 204 or not r.content:
            return None
        return r.json()

    # `_json` con nombre de lo que devuelve el endpoint, para que el tipo llegue a quien llama. Es un
    # cast, no una comprobación: la forma la fija el contrato de la API (el mismo que usa el
    # frontend), y validarla aquí cambiaría lo que ve la herramienta ante una respuesta rara.
    async def _obj(self, method: str, path: str, **kw: Any) -> dict[str, Any]:
        return cast(dict[str, Any], await self._json(method, path, **kw))

    async def _list(self, method: str, path: str, **kw: Any) -> list[dict[str, Any]]:
        return cast(list[dict[str, Any]], await self._json(method, path, **kw))

    async def _list_clean(self, method: str, path: str, **kw: Any) -> list[dict[str, Any]]:
        """`_list`, sin la clave que lleve una dirección guardada antes de FV-20."""
        return cast(list[dict[str, Any]], datos_sin_clave(await self._list(method, path, **kw)))

    # ── cuenta / espacios / miembros ─────────────────────────────────────────
    async def me(self) -> dict[str, Any]:
        return await self._obj("GET", "/me")

    async def list_spaces(self) -> list[dict[str, Any]]:
        return await self._list("GET", "/spaces")

    async def create_space(self, name: str) -> dict[str, Any]:
        return await self._obj("POST", "/spaces", json={"name": name})

    async def edit_space(self, space_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        """PATCH del nombre, la descripción o el icono; lo que no va no cambia (FNV-400)."""
        return await self._obj("PATCH", f"/spaces/{space_id}", json=changes)

    async def get_agent_profile(self, space_id: str) -> dict[str, Any]:
        return await self._obj("GET", f"/spaces/{space_id}/agent-profile")

    async def update_agent_profile(self, space_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        """PUT, pero parcial: el backend deja como está lo que no va."""
        return await self._obj("PUT", f"/spaces/{space_id}/agent-profile", json=changes)

    async def list_space_repos(self, space_id: str) -> list[dict[str, Any]]:
        return await self._list_clean("GET", f"/spaces/{space_id}/repos")

    async def register_space_repo(self, space_id: str, url: str) -> list[dict[str, Any]]:
        return await self._list_clean("POST", f"/spaces/{space_id}/repos", json={"url": sin_clave(url)})

    async def unregister_space_repo(self, space_id: str, repo_id: str) -> list[dict[str, Any]]:
        return await self._list_clean("DELETE", f"/spaces/{space_id}/repos/{repo_id}")

    async def list_members(self, space_id: str) -> list[dict[str, Any]]:
        return await self._list("GET", f"/spaces/{space_id}/members")

    # ── tableros / iniciativas ───────────────────────────────────────────────
    async def list_personal_boards(self) -> list[dict[str, Any]]:
        return await self._list("GET", "/me/boards")

    async def list_space_initiatives(self, space_id: str) -> list[dict[str, Any]]:
        return await self._list("GET", f"/spaces/{space_id}/initiatives")

    async def get_initiative(self, initiative_id: str) -> dict[str, Any]:
        return await self._obj("GET", f"/initiatives/{initiative_id}")

    async def list_board_presets(self) -> list[dict[str, Any]]:
        """Catálogo de plantillas de columnas para el alta (FNV-257): key, label, template,
        is_default y las columnas de cada una con su categoría."""
        return await self._list("GET", "/board-presets")

    async def create_personal_board(
        self,
        title: str,
        preset: str | None = None,
        columns: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return await self._obj("POST", "/me/boards", json=_board_body(title, preset, columns))

    async def create_space_board(
        self,
        space_id: str,
        title: str,
        preset: str | None = None,
        columns: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return await self._obj(
            "POST", f"/spaces/{space_id}/boards", json=_board_body(title, preset, columns)
        )

    async def move_board(self, initiative_id: str, space_id: str) -> dict[str, Any]:
        return await self._obj(
            "POST", f"/initiatives/{initiative_id}/move", json={"space_id": space_id}
        )

    async def edit_board(self, initiative_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        """PATCH de los ajustes del tablero (FNV-403); `sprint_capacity: null` la quita."""
        return await self._obj("PATCH", f"/initiatives/{initiative_id}/board", json=changes)

    async def rename_board_key(self, initiative_id: str, key: str) -> dict[str, Any]:
        return await self._obj("POST", f"/initiatives/{initiative_id}/key", json={"key": key})

    # ── columnas del tablero (ADR-0014 E2·CRUD; en el MCP desde FNV-267) ──────
    # Las reglas (tope de 10, nombres sin repetir, ≥1 de entrada y ≥1 de cierre, y a dónde van
    # las tarjetas al borrar) las hace cumplir el servidor: aquí se llama y se deja hablar al error.
    async def add_column(
        self, initiative_id: str, name: str, category: str, color: str | None = None
    ) -> None:
        body: dict[str, Any] = {"name": name, "category": category}
        if color:
            body["color"] = color
        await self._json("POST", f"/initiatives/{initiative_id}/columns", json=body)

    async def rename_column(self, initiative_id: str, column_id: str, name: str) -> None:
        await self._json(
            "POST", f"/initiatives/{initiative_id}/columns/{column_id}/rename", json={"name": name}
        )

    async def set_column_category(
        self, initiative_id: str, column_id: str, category: str
    ) -> None:
        await self._json(
            "POST",
            f"/initiatives/{initiative_id}/columns/{column_id}/category",
            json={"category": category},
        )

    async def set_column_color(
        self, initiative_id: str, column_id: str, color: str | None
    ) -> None:
        await self._json(
            "POST",
            f"/initiatives/{initiative_id}/columns/{column_id}/color",
            json={"color": color},
        )

    async def reorder_columns(self, initiative_id: str, column_ids: list[str]) -> None:
        await self._json(
            "POST",
            f"/initiatives/{initiative_id}/columns/reorder",
            json={"column_ids": column_ids},
        )

    async def delete_column(
        self, initiative_id: str, column_id: str, reassign_to: str | None = None
    ) -> None:
        params = {"reassign_to": reassign_to} if reassign_to else None
        await self._json(
            "DELETE", f"/initiatives/{initiative_id}/columns/{column_id}", params=params
        )

    # ── tarjetas (Kanban) ────────────────────────────────────────────────────
    async def create_task(self, initiative_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._obj("POST", f"/initiatives/{initiative_id}/tasks", json=body)

    async def move_task(
        self, initiative_id: str, task_id: str, column_id: str, order: int
    ) -> dict[str, Any]:
        return await self._obj(
            "POST",
            f"/initiatives/{initiative_id}/tasks/{task_id}/move",
            json={"column_id": column_id, "order": order},
        )

    async def edit_task(
        self, initiative_id: str, task_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._obj(
            "POST", f"/initiatives/{initiative_id}/tasks/{task_id}/edit", json=body
        )

    async def delete_task(self, initiative_id: str, task_id: str) -> None:
        await self._json("DELETE", f"/initiatives/{initiative_id}/tasks/{task_id}")

    # ── jerarquía / campos ricos (ADR-0014, E3/E6) ───────────────────────────
    async def set_task_hierarchy(
        self, initiative_id: str, task_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._obj(
            "POST", f"/initiatives/{initiative_id}/tasks/{task_id}/hierarchy", json=body
        )

    async def set_task_details(
        self, initiative_id: str, task_id: str, body: dict[str, Any]
    ) -> dict[str, Any]:
        return await self._obj(
            "POST", f"/initiatives/{initiative_id}/tasks/{task_id}/details", json=body
        )

    # ── etiquetas (ADR-0014, E3·D/E6) ────────────────────────────────────────
    async def list_labels(self, initiative_id: str) -> list[dict[str, Any]]:
        return await self._list("GET", f"/initiatives/{initiative_id}/labels")

    async def create_label(
        self, initiative_id: str, name: str, color: str | None = None
    ) -> dict[str, Any]:
        return await self._obj(
            "POST", f"/initiatives/{initiative_id}/labels", json={"name": name, "color": color}
        )

    async def set_task_labels(
        self, initiative_id: str, task_id: str, label_ids: list[str]
    ) -> list[dict[str, Any]]:
        return await self._list(
            "PUT",
            f"/initiatives/{initiative_id}/tasks/{task_id}/labels",
            json={"label_ids": label_ids},
        )

    # ── vínculos (ADR-0014, E3·E/E6) ─────────────────────────────────────────
    async def link_tasks(
        self, initiative_id: str, task_id: str, target_id: str, link_type: str
    ) -> list[dict[str, Any]]:
        return await self._list(
            "POST",
            f"/initiatives/{initiative_id}/tasks/{task_id}/links",
            json={"target_id": target_id, "link_type": link_type},
        )

    async def list_task_links(self, initiative_id: str, task_id: str) -> list[dict[str, Any]]:
        return await self._list(
            "GET", f"/initiatives/{initiative_id}/tasks/{task_id}/links"
        )

    async def unlink_tasks(
        self, initiative_id: str, task_id: str, link_id: str
    ) -> list[dict[str, Any]]:
        """DELETE de un vínculo por su id; devuelve los vínculos restantes de la tarjeta."""
        return await self._list(
            "DELETE", f"/initiatives/{initiative_id}/tasks/{task_id}/links/{link_id}"
        )

    # ── vínculos de repositorio (ADR-0016, Opción A) ─────────────────────────
    async def link_repo(
        self, initiative_id: str, task_id: str, url: str, kind: str, title: str
    ) -> list[dict[str, Any]]:
        return await self._list_clean(
            "POST",
            f"/initiatives/{initiative_id}/tasks/{task_id}/repo-links",
            json=datos_sin_clave({"url": url, "kind": kind, "title": title}),
        )

    async def list_repo_links(self, initiative_id: str, task_id: str) -> list[dict[str, Any]]:
        return await self._list_clean(
            "GET", f"/initiatives/{initiative_id}/tasks/{task_id}/repo-links"
        )

    async def unlink_repo(
        self, initiative_id: str, task_id: str, link_id: str
    ) -> list[dict[str, Any]]:
        """DELETE de un vínculo de repo por su id; devuelve los restantes de la tarjeta."""
        return await self._list_clean(
            "DELETE", f"/initiatives/{initiative_id}/tasks/{task_id}/repo-links/{link_id}"
        )

    # ── historial estructurado (ADR-0014, E4/E6) ─────────────────────────────
    async def get_task_history(self, initiative_id: str, task_id: str) -> list[dict[str, Any]]:
        entries = await self._list("GET", f"/initiatives/{initiative_id}/tasks/{task_id}/history")
        for e in entries:
            if e.get("field") == "repo_link":  # `<tipo>:<url>`
                for lado in ("from_value", "to_value"):
                    tipo, sep, url = str(e.get(lado) or "").partition(":")
                    e[lado] = f"{tipo}{sep}{sin_clave(url)}" or None
        return entries

    # ── sprints (ADR-0014, E5/E6) ────────────────────────────────────────────
    async def list_sprints(self, initiative_id: str) -> list[dict[str, Any]]:
        return await self._list("GET", f"/initiatives/{initiative_id}/sprints")

    async def create_sprint(self, initiative_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._obj("POST", f"/initiatives/{initiative_id}/sprints", json=body)

    async def start_sprint(self, initiative_id: str, sprint_id: str) -> dict[str, Any]:
        return await self._obj(
            "POST", f"/initiatives/{initiative_id}/sprints/{sprint_id}/start"
        )

    async def complete_sprint(self, initiative_id: str, sprint_id: str) -> dict[str, Any]:
        return await self._obj(
            "POST", f"/initiatives/{initiative_id}/sprints/{sprint_id}/complete", json={}
        )

    async def assign_task_sprint(
        self, initiative_id: str, task_id: str, sprint_id: str | None
    ) -> dict[str, Any]:
        return await self._obj(
            "POST",
            f"/initiatives/{initiative_id}/tasks/{task_id}/sprint",
            json={"sprint_id": sprint_id},
        )

    async def create_tasks_from_seeds(
        self, initiative_id: str, seed_ids: list[str]
    ) -> list[dict[str, Any]]:
        return await self._list(
            "POST", f"/initiatives/{initiative_id}/tasks/from-seeds", json={"seed_ids": seed_ids}
        )

    # ── comentarios / historial de la tarjeta ────────────────────────────────
    async def list_task_comments(
        self, initiative_id: str, task_id: str
    ) -> list[dict[str, Any]]:
        comments = await self._list("GET", f"/initiatives/{initiative_id}/tasks/{task_id}/comments")
        return [{**c, "meta": datos_sin_clave(c.get("meta"))} for c in comments]

    async def add_task_comment(
        self,
        initiative_id: str,
        task_id: str,
        content: str,
        *,
        as_agent: bool = True,
        entry_kind: str = "nota",
        meta: dict[str, Any] | None = None,
        agent_source: str | None = None,
        agent_model: str | None = None,
    ) -> dict[str, Any]:
        """Agrega un aporte al historial de la tarjeta. `as_agent=True`: lo marca como del
        agente (default para el MCP; procedencia `ia`); la API igual guarda quién actúa como
        `author_id`. `entry_kind` tipa el aporte (ADR-0017): avance/criterio/decision/bloqueo/
        verificacion/pregunta/nota. `meta` es JSON libre (p. ej. refs de commit).
        `agent_source` identifica el cliente MCP que originó el aporte y `agent_model` el modelo
        concreto declarado para esa llamada."""
        payload: dict[str, Any] = {
            "content": content,
            "as_agent": as_agent,
            "entry_kind": entry_kind,
        }
        if meta is not None:
            payload["meta"] = datos_sin_clave(meta)
        if as_agent and agent_source is not None:
            payload["agent_source"] = agent_source
        if as_agent and agent_model is not None:
            payload["agent_model"] = agent_model
        return await self._obj(
            "POST",
            f"/initiatives/{initiative_id}/tasks/{task_id}/comments",
            json=payload,
        )

    # ── datos promovidos con gate: criterios + decisiones (ADR-0017 F2) ──────
    async def add_task_criterion(
        self,
        initiative_id: str,
        task_id: str,
        text: str,
        *,
        as_agent: bool = True,
        supersedes_id: str | None = None,
    ) -> dict[str, Any]:
        """Añade un criterio de aceptación. `as_agent=True` (default del MCP) ⇒ nace `proposed`
        (procedencia `ia`); una persona lo acepta/descarta en el tablero. `supersedes_id`: el
        criterio aceptado que este sustituye (FNV-325); al aceptarse, aquel queda retirado."""
        payload: dict[str, Any] = {"text": text, "as_agent": as_agent}
        if supersedes_id:
            payload["supersedes_id"] = supersedes_id
        return await self._obj(
            "POST",
            f"/initiatives/{initiative_id}/tasks/{task_id}/criteria",
            json=payload,
        )

    async def update_task_criterion(
        self, initiative_id: str, task_id: str, criterion_id: str, text: str
    ) -> dict[str, Any]:
        """Corrige el texto de un criterio. Como IA: el backend solo lo deja si sigue propuesto."""
        return await self._obj(
            "PATCH",
            f"/initiatives/{initiative_id}/tasks/{task_id}/criteria/{criterion_id}",
            json={"text": text, "as_agent": True},
        )

    async def retire_task_criterion(
        self, initiative_id: str, task_id: str, criterion_id: str, superseded_by: str | None
    ) -> dict[str, Any]:
        """Retira un criterio aceptado que dejó de aplicar (FNV-325): veredicto humano."""
        return await self._obj(
            "POST",
            f"/initiatives/{initiative_id}/tasks/{task_id}/criteria/{criterion_id}/retire",
            json={"superseded_by": superseded_by},
        )

    async def add_task_decision(
        self,
        initiative_id: str,
        task_id: str,
        title: str,
        rationale: str = "",
        *,
        as_agent: bool = True,
        repo_link_id: str | None = None,
        supersedes_id: str | None = None,
    ) -> dict[str, Any]:
        """Registra una decisión (ADR-lite). `as_agent=True` ⇒ nace `proposed`. `repo_link_id` la
        ata a un vínculo de repo (ADR-0016) para la trazabilidad IA→código. `supersedes_id`: la
        decisión aceptada que esta sustituye (FNV-325)."""
        payload: dict[str, Any] = {
            "title": title,
            "rationale": rationale,
            "as_agent": as_agent,
        }
        if repo_link_id:
            payload["repo_link_id"] = repo_link_id
        if supersedes_id:
            payload["supersedes_id"] = supersedes_id
        return await self._obj(
            "POST",
            f"/initiatives/{initiative_id}/tasks/{task_id}/decisions",
            json=payload,
        )

    async def edit_task_decision(
        self, initiative_id: str, task_id: str, decision_id: str, title: str, rationale: str
    ) -> dict[str, Any]:
        """Corrige título y fundamento. Como IA: el backend solo lo deja si sigue propuesta."""
        return await self._obj(
            "PUT",
            f"/initiatives/{initiative_id}/tasks/{task_id}/decisions/{decision_id}",
            json={"title": title, "rationale": rationale, "as_agent": True},
        )

    async def retire_task_decision(
        self, initiative_id: str, task_id: str, decision_id: str, superseded_by: str | None
    ) -> dict[str, Any]:
        """Retira una decisión aceptada que dejó de regir (FNV-325): veredicto humano."""
        return await self._obj(
            "POST",
            f"/initiatives/{initiative_id}/tasks/{task_id}/decisions/{decision_id}/retire",
            json={"superseded_by": superseded_by},
        )

    async def list_task_criteria(
        self, initiative_id: str, task_id: str
    ) -> list[dict[str, Any]]:
        """Criterios de aceptación de una tarjeta con su estado del gate (proposed/accepted/
        rejected), procedencia y si ya se cumplen (`checked`)."""
        return await self._list(
            "GET", f"/initiatives/{initiative_id}/tasks/{task_id}/criteria"
        )

    async def review_task_criterion(
        self, initiative_id: str, task_id: str, criterion_id: str, *, accept: bool
    ) -> dict[str, Any]:
        """Gate humano de un criterio: `accept=True` lo vuelve oficial; `False` lo descarta."""
        verb = "accept" if accept else "reject"
        return await self._obj(
            "POST",
            f"/initiatives/{initiative_id}/tasks/{task_id}/criteria/{criterion_id}/{verb}",
        )

    async def list_task_decisions(
        self, initiative_id: str, task_id: str
    ) -> list[dict[str, Any]]:
        """Decisiones de diseño de una tarjeta con su estado del gate (proposed/accepted/
        rejected), procedencia y el vínculo de repo al que atan (si lo hay)."""
        return await self._list(
            "GET", f"/initiatives/{initiative_id}/tasks/{task_id}/decisions"
        )

    async def review_task_decision(
        self, initiative_id: str, task_id: str, decision_id: str, *, accept: bool
    ) -> dict[str, Any]:
        """Gate humano de una decisión: `accept=True` la vuelve oficial; `False` la descarta."""
        verb = "accept" if accept else "reject"
        return await self._obj(
            "POST",
            f"/initiatives/{initiative_id}/tasks/{task_id}/decisions/{decision_id}/{verb}",
        )

    async def review_task_proposal(
        self, initiative_id: str, task_id: str, *, accept: bool
    ) -> dict[str, Any]:
        """Gate humano de una tarjeta propuesta por la IA (`status_agent="proposed"`):
        `accept=True` la vuelve oficial; `False` la marca `rejected` (el front la oculta)."""
        verb = "accept" if accept else "reject"
        return await self._obj(
            "POST", f"/initiatives/{initiative_id}/tasks/{task_id}/{verb}"
        )

    # ── casos de prueba (FNV-127) ────────────────────────────────────────────
    async def add_test_case(
        self,
        initiative_id: str,
        task_id: str,
        title: str,
        steps: str = "",
        expected: str = "",
        *,
        as_agent: bool = True,
    ) -> dict[str, Any]:
        """Deja un caso de prueba en un entregable (historia, o tarea/bug/incidencia suelta; el
        backend rechaza épicas y subtareas). `as_agent=True` (default del MCP) ⇒ procedencia `ia`.
        Nace `pending`: no hay gate, se valida corriéndolo."""
        return await self._obj(
            "POST",
            f"/initiatives/{initiative_id}/tasks/{task_id}/test-cases",
            json={"title": title, "steps": steps, "expected": expected, "as_agent": as_agent},
        )

    async def list_test_cases(
        self, initiative_id: str, task_id: str
    ) -> list[dict[str, Any]]:
        """Casos de prueba de una tarjeta con su estado (`pending`/`passed`/`failed`), pasos,
        resultado esperado y procedencia."""
        return await self._list(
            "GET", f"/initiatives/{initiative_id}/tasks/{task_id}/test-cases"
        )

    async def mark_test_case(
        self, initiative_id: str, task_id: str, test_case_id: str, status: str
    ) -> dict[str, Any]:
        """Registra el resultado de correr un caso: `status` = passed | failed | pending."""
        return await self._obj(
            "PATCH",
            f"/initiatives/{initiative_id}/tasks/{task_id}/test-cases/{test_case_id}",
            json={"status": status},
        )

    async def list_test_executions(
        self, initiative_id: str, task_id: str, test_case_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Bitácora de corridas de los casos de prueba (FNV-159): todas las de la tarjeta o, con
        `test_case_id`, las de un caso. Cada corrida lleva resultado, autor, etapa y fecha."""
        params = {"test_case_id": test_case_id} if test_case_id else None
        return await self._list(
            "GET",
            f"/initiatives/{initiative_id}/tasks/{task_id}/test-executions",
            params=params,
        )

    # ── adjuntos (E-attachments) ─────────────────────────────────────────────
    async def list_task_attachments(
        self, initiative_id: str, task_id: str
    ) -> list[dict[str, Any]]:
        return await self._list(
            "GET", f"/initiatives/{initiative_id}/tasks/{task_id}/attachments"
        )

    async def read_task_attachment(
        self, initiative_id: str, task_id: str, attachment_id: str
    ) -> tuple[bytes, str, str]:
        """Descarga los bytes de un adjunto. Devuelve (data, content_type, filename).

        Usa `_req` (no `_json`): el endpoint sirve bytes crudos con el `content_type` real en el
        header, no JSON. El backend valida que el adjunto pertenezca a la tarea (404 si no).

        Desde el ADR-0021 de Foundry hay dos respuestas (FNV-494). Un adjunto de antes, aún sin
        migrar, llega con sus bytes, como siempre. Uno del almacén de objetos llega como un `302` a
        una URL firmada que dura 5 minutos (R2, o `/api/v1/files/_local/…` con el almacén local), y
        los bytes, con su tipo y su nombre, los da esa URL. httpx no sigue redirecciones por
        omisión: antes se leía el cuerpo vacío del `302`.
        """
        r = await self._req(
            "GET",
            f"/initiatives/{initiative_id}/tasks/{task_id}/attachments/{attachment_id}",
        )
        if 300 <= r.status_code < 400:
            r = await self._download_signed(r)
        content_type = (
            r.headers.get("content-type") or "application/octet-stream"
        ).split(";")[0].strip()
        filename = _filename_from_disposition(r.headers.get("content-disposition")) or attachment_id
        return r.content, content_type, filename

    async def _download_signed(self, redirect: httpx.Response) -> httpx.Response:
        """Baja los bytes de la URL firmada a la que apunta un `302` de Foundry.

        Se sigue a mano, no con `follow_redirects`, para que la segunda petición salga sin las
        cabeceras de `_req`: ni el `Authorization` de Foundry ni las `X-Foundry-Agent-*`. La URL ya
        lleva su permiso; R2 rechaza una petición con dos firmas (la suya y un `Bearer`), y el
        token de Foundry no tiene por qué salir de Foundry. Una ruta (el almacén local) se resuelve
        contra la dirección de Foundry, no contra la base de la API.

        La URL no sale en ningún mensaje de error: mientras no caduca, es una credencial.
        """
        location = redirect.headers.get("location")
        if not location:
            raise FoundryError(
                f"Foundry respondió {redirect.status_code} sin decir de dónde bajar el adjunto "
                "(falta la cabecera `Location`)."
            )
        url = redirect.request.url.join(location)
        try:
            r = await self._c.get(url)
        except httpx.TimeoutException as e:
            raise FoundryError(
                f"El almacén de archivos ({url.host}) no respondió a tiempo al bajar el adjunto: "
                f"{type(e).__name__}."
            ) from e
        except httpx.HTTPError as e:
            raise FoundryError(
                f"No se pudo bajar el adjunto del almacén de archivos ({url.host}): "
                f"{type(e).__name__}."
            ) from e
        if not r.is_success:
            raise FoundryError(_signed_download_error(r))
        return r

    async def add_task_attachment(
        self,
        initiative_id: str,
        task_id: str,
        filename: str,
        content_type: str,
        data: bytes,
    ) -> dict[str, Any]:
        """Sube un adjunto a una tarjeta (multipart, como el formulario del navegador).

        No usa `json=`: el endpoint espera un `UploadFile`, así que va en `files=`. El backend
        rechaza lo vacío (400) y lo que pase de 10 MB (413).
        """
        return await self._obj(
            "POST",
            f"/initiatives/{initiative_id}/tasks/{task_id}/attachments",
            files={"file": (filename, data, content_type)},
        )

    async def delete_task_attachment(
        self, initiative_id: str, task_id: str, attachment_id: str
    ) -> None:
        await self._json(
            "DELETE",
            f"/initiatives/{initiative_id}/tasks/{task_id}/attachments/{attachment_id}",
        )

    # ── notas (contexto docs; FNV-131/132) ───────────────────────────────────
    async def list_documents(self, space_id: str) -> list[dict[str, Any]]:
        return await self._list("GET", f"/spaces/{space_id}/documents")

    async def get_document(self, document_id: str) -> dict[str, Any]:
        """El documento + sus bloques materializados (la foto que también ve la búsqueda)."""
        return await self._obj("GET", f"/documents/{document_id}")

    async def create_document(
        self, space_id: str, title: str, parent_id: str | None = None
    ) -> dict[str, Any]:
        return await self._obj(
            "POST",
            f"/spaces/{space_id}/documents",
            json={"title": title, "parent_id": parent_id},
        )

    async def update_document(self, document_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._obj("PATCH", f"/documents/{document_id}", json=body)

    async def delete_document(self, document_id: str) -> None:
        await self._json("DELETE", f"/documents/{document_id}")

    async def write_document(
        self, document_id: str, markdown: str, mode: str
    ) -> dict[str, Any]:
        """PUT /documents/{id}/content (FNV-130): el servidor traduce el markdown a bloques."""
        return await self._obj(
            "PUT",
            f"/documents/{document_id}/content",
            json={"markdown": markdown, "mode": mode},
        )

    async def link_document_mention(
        self, document_id: str, target_id: str, lead: str = ""
    ) -> dict[str, Any]:
        """POST /documents/{id}/mentions (FNV-132): ata la nota a una tarjeta/semilla existente."""
        return await self._obj(
            "POST",
            f"/documents/{document_id}/mentions",
            json={"target_id": target_id, "lead": lead},
        )

    async def search_documents(self, space_id: str, query: str) -> list[dict[str, Any]]:
        return await self._list(
            "GET", f"/spaces/{space_id}/documents/search", params={"q": query}
        )

    async def document_backlinks(self, document_id: str) -> list[dict[str, Any]]:
        return await self._list("GET", f"/documents/{document_id}/backlinks")

    async def extract_tasks_from_document(
        self, document_id: str, initiative_id: str
    ) -> list[dict[str, Any]]:
        return await self._list(
            "POST",
            f"/documents/{document_id}/extract-tasks",
            json={"initiative_id": initiative_id},
        )

    async def task_origin(self, task_id: str) -> dict[str, Any] | None:
        origin: dict[str, Any] | None = await self._json("GET", f"/tasks/{task_id}/origin")
        return origin

    async def task_mentions(self, task_id: str) -> list[dict[str, Any]]:
        return await self._list("GET", f"/tasks/{task_id}/mentions")

    # ── Novedades: lo que ven todos en Inicio › Novedades (FNV-562) ──────────
    # Viven en la Consola: las escribe y publica quien tiene en ella permiso de escritura en
    # «contenido» (roles Dueño y Contenido). El backend lo valida; el MCP lo mira antes para
    # poder explicarlo, y para no preguntarle a nadie si publica lo que su cuenta no puede.
    async def console_me(self) -> dict[str, Any]:
        """El rol de la cuenta en la Consola y qué secciones lee o escribe (403 si no tiene rol)."""
        return await self._obj("GET", "/console/me")

    async def list_novedades(self) -> dict[str, Any]:
        """`configured` y las Novedades por estado: `proposals`, `published` y `retired`."""
        return await self._obj("GET", "/console/novedades")

    async def create_novedad(
        self, title: str, body: str, tag: str | None, task_keys: list[str]
    ) -> dict[str, Any]:
        """Nace `propuesta` («Para publicar»). Desde un agente, `task_keys` es obligatorio: las
        tarjetas que cuenta, de los tableros del Área del proyecto."""
        return await self._obj(
            "POST",
            "/console/novedades",
            json={"title": title, "body": body, "tag": tag, "task_keys": task_keys},
        )

    async def update_novedad(self, novedad_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        """PATCH parcial (`title`, `body`, `tag`): lo que no viaja se queda. `tag: None` la deja
        sin clase."""
        return await self._obj("PATCH", f"/console/novedades/{novedad_id}", json=changes)

    async def publish_novedad(self, novedad_id: str) -> dict[str, Any]:
        return await self._obj("POST", f"/console/novedades/{novedad_id}/publish")

    async def retire_novedad(self, novedad_id: str) -> dict[str, Any]:
        """Deja de verse en Novedades sin borrarse. Solo una que esté publicada."""
        return await self._obj("POST", f"/console/novedades/{novedad_id}/retire")

    async def close(self) -> None:
        await self._c.aclose()


def _board_body(
    title: str, preset: str | None, columns: list[dict[str, Any]] | None
) -> dict[str, Any]:
    """Cuerpo del alta de un tablero. Cada parte solo viaja si se eligió: sin `preset` manda el que
    el backend tenga por omisión, y sin `columns` las de la plantilla. Con columnas a medida el
    preset sigue yendo, porque es quien decide la plantilla del tablero —y con ella los sprints."""
    body: dict[str, Any] = {"title": title}
    if preset:
        body["preset"] = preset
    if columns:
        body["columns"] = columns
    return body


def _error_message(r: httpx.Response, *, access_token: bool = False) -> str:
    """Construye un mensaje de error accionable a partir de la respuesta (usa `detail` si viene).
    `access_token`: la petición iba con un token de acceso, que no abre todo (FV-10)."""
    detail: Any = None
    try:
        body = r.json()
        if isinstance(body, dict):
            # FastAPI manda el motivo en `detail`; las reglas de negocio de Foundry viajan en
            # `error.message` (el handler de DomainError). Mirar solo `detail` dejaba un
            # «400: None» que no dice QUÉ regla se rompió — justo lo que hay que contar.
            detail = body.get("detail")
            if detail is None:
                error = body.get("error")
                detail = error.get("message") if isinstance(error, dict) else error
        else:
            detail = body
    except Exception:  # respuesta no-JSON
        detail = (r.text or "").strip()[:300]
    if detail is None or detail == "":
        detail = (r.text or "").strip()[:300] or "sin detalle"
    hint = {
        401: "no autenticado",
        403: "permiso denegado (¿rol observador, o la cuenta no es miembro del espacio?)",
        404: "no encontrado (¿id correcto? ¿la cuenta ve ese tablero/espacio?)",
        422: "cuerpo inválido",
    }.get(r.status_code, "")
    # El motivo llega en el idioma de la cuenta, y en los tres dice «token»; el del rol, nunca.
    if r.status_code == 403 and access_token and "token" in str(detail).lower():
        hint = "eso lo hace una persona en la web de Foundry, o tras entrar con su correo (`login`)"
    tail = f" — {hint}" if hint else ""
    return f"Foundry API {r.status_code}: {detail}{tail}"


def _signed_download_error(r: httpx.Response) -> str:
    """El fallo al bajar de una URL firmada, contado como lo que es (FNV-494).

    No vale `_error_message`: un 403 aquí no es un rol de Foundry, sino una URL que no vale o ya
    caducó. El motivo lo da el almacén: R2 lo manda en XML (`<Message>`) y el almacén local, en el
    `detail` de FastAPI. La URL no se repite: mientras no caduca, es una credencial.
    """
    text = (r.text or "").strip()
    reason: Any = None
    xml = re.search(r"<Message>(.*?)</Message>", text, re.DOTALL)
    if xml:
        reason = xml.group(1).strip()
    else:
        try:
            body = r.json()
            reason = body.get("detail") if isinstance(body, dict) else body
        except ValueError:  # ni XML ni JSON
            reason = text[:200]
    said = f" ({reason})" if reason else ""
    where = f"el almacén de archivos ({r.request.url.host}) respondió {r.status_code}{said}"
    if r.status_code in (401, 403):
        return (
            f"No se pudo bajar el adjunto: su URL firmada no vale o ya caducó (duran 5 minutos); "
            f"{where}. Vuelve a llamar a `read_task_attachment`: cada llamada pide una nueva."
        )
    if r.status_code == 404:
        return f"No se pudo bajar el adjunto: el archivo ya no está en el almacén; {where}."
    return f"No se pudo bajar el adjunto: {where}."


def _filename_from_disposition(value: str | None) -> str | None:
    """Extrae el nombre de archivo de un header Content-Disposition.

    Foundry manda dos (`… filename="reunin.md"; filename*=UTF-8''reuni%C3%B3n.md`): `filename*`
    lleva el nombre real en UTF-8 (RFC 6266) y `filename`, un respaldo ASCII sin tildes para los
    clientes viejos. Se prefiere `filename*`; si no viene o no se puede leer, el respaldo. Antes
    solo se leía el respaldo, y «reunión.md» llegaba como «reunin.md» (FNV-508).
    """
    if not value:
        return None
    extended = re.search(r"filename\*\s*=\s*([^;]+)", value, re.IGNORECASE)
    if extended:
        name = _decode_ext_value(extended.group(1))
        if name:
            return name
    quoted = re.search(r'filename\s*=\s*"([^"]+)"', value, re.IGNORECASE)
    if quoted:
        return quoted.group(1)
    bare = re.search(r"filename\s*=\s*([^;]+)", value, re.IGNORECASE)
    return bare.group(1).strip() if bare else None


def _decode_ext_value(raw: str) -> str | None:
    """Lee un valor extendido de RFC 5987 (`charset'idioma'texto%XX`); `None` si no se puede."""
    parts = raw.strip().strip('"').split("'", 2)
    if len(parts) != 3:
        return None
    charset, _language, encoded = parts
    try:
        name = unquote(encoded, encoding=charset or "utf-8", errors="strict")
    except (LookupError, UnicodeDecodeError):  # un charset que no existe o bytes que no son de él
        return None
    return name.strip() or None
