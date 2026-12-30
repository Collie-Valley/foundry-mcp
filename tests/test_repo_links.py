"""Un commit citado dos veces en la misma tarjeta no puede tumbar el aporte que lo cita.

Salió cerrando FNV-317: una decisión enlazó el commit y el avance que la contaba, con la misma URL,
falló entero con «400: Esa URL ya está vinculada a la tarjeta». El avance era lo que importaba.
"""

from __future__ import annotations

from typing import Any
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

import httpx

from foundry_mcp import server
from foundry_mcp.foundry import FoundryClient, FoundryError
from foundry_mcp.repo_urls import clave_cortada, datos_sin_clave, sin_clave

URL = "https://github.com/acme/repo/commit/5cb22aa"


def _cliente(ya_enlazado: bool) -> AsyncMock:
    client = AsyncMock(spec=FoundryClient)
    existentes = [{"id": "rl1", "url": URL, "kind": "commit"}] if ya_enlazado else []
    client.list_repo_links.return_value = existentes
    client.link_repo.return_value = [{"id": "rl1", "url": URL, "kind": "commit"}]
    client.add_task_comment.return_value = {"id": "c1"}
    client.add_task_decision.return_value = {"id": "d1"}
    return client


class RepeatedRepoLinkTests(IsolatedAsyncioTestCase):
    async def _progreso(self, client: AsyncMock) -> Any:
        with (
            patch("foundry_mcp.server._prepare", return_value=client),
            patch("foundry_mcp.server._agent_source", return_value="codex"),
        ):
            return await server.report_progress(
                object(),  # type: ignore[arg-type]
                "ini",
                "t1",
                "avance",
                repo_url=URL,
            )

    async def test_progress_with_an_already_linked_commit_is_still_recorded(self) -> None:
        client = _cliente(ya_enlazado=True)
        self.assertEqual(await self._progreso(client), {"id": "c1"})
        client.link_repo.assert_not_awaited()  # no se repite el enlace que daría 400
        meta = client.add_task_comment.await_args.kwargs["meta"]
        self.assertEqual(meta["repo_url"], URL)  # la entrada sigue enseñando su commit

    async def test_a_new_commit_is_linked_once(self) -> None:
        client = _cliente(ya_enlazado=False)
        await self._progreso(client)
        client.link_repo.assert_awaited_once_with("ini", "t1", URL, "commit", "")

    async def test_a_decision_reuses_the_existing_link(self) -> None:
        client = _cliente(ya_enlazado=True)
        with patch("foundry_mcp.server._prepare", return_value=client):
            await server.record_decision(
                object(),  # type: ignore[arg-type]
                "ini",
                "t1",
                "Elegí A",
                repo_url=URL,
            )
        client.link_repo.assert_not_awaited()
        self.assertEqual(client.add_task_decision.await_args.kwargs["repo_link_id"], "rl1")

    async def test_linking_twice_with_the_tool_is_harmless(self) -> None:
        client = _cliente(ya_enlazado=True)
        with patch("foundry_mcp.server._prepare", return_value=client):
            links = await server.link_repo(object(), "ini", "t1", URL, "commit")  # type: ignore[arg-type]
        client.link_repo.assert_not_awaited()
        self.assertEqual([lk["url"] for lk in links], [URL])


CON_CLAVE = "HTTPS://ana:clave-inventada@github.com/acme/repo/commit/5cb22aa"
PARTIDA = "https://ana:clave/inventada@github.com/x/y"


class RepoUrlTests(TestCase):
    """FV-21: las mismas reglas con las que Foundry guarda la dirección (FV-20)."""

    def test_only_the_credentials_go_away(self) -> None:
        for escrita, limpia in (
            (CON_CLAVE, URL),
            ("https://clave-inventada@github.com/x/y", "https://github.com/x/y"),
            ("https://ana:cl@ve@github.com/x/y", "https://github.com/x/y"),
            ("https://CASA\\ana:clave@github.com/x/y", "https://github.com/x/y"),
            ("https://ana:clave@github.com/equipo uno/y", "https://github.com/equipo uno/y"),
            ("https://Ana Luz:clave@github.com/x/y", "https://github.com/x/y"),
            ("https://ana:cla ve@github.com/x/y", "https://github.com/x/y"),
            ("git+https://ana:clave@github.com/x/y", "git+https://github.com/x/y"),
            ("ssh://git:clave@gitlab.com:2222/x/y", "ssh://git@gitlab.com:2222/x/y"),
            # Lo que no lleva clave se queda como está.
            ("ssh://git@github.com:x/y.git", "ssh://git@github.com:x/y.git"),
            ("git@github.com:x/y.git", "git@github.com:x/y.git"),
            ("https://github.com/x/y/tree/paquete@1.0", "https://github.com/x/y/tree/paquete@1.0"),
            ("https://[2001:db8::1]:8443/x/p@1", "https://[2001:db8::1]:8443/x/p@1"),
            ("https://ci.pe/1 falló: avisar a ana@pe", "https://ci.pe/1 falló: avisar a ana@pe"),
            ("D:/local", "D:/local"),
        ):
            self.assertEqual(sin_clave(escrita), limpia)
            self.assertFalse(clave_cortada(escrita), escrita)

    def test_an_address_cut_by_its_password_is_hidden(self) -> None:
        """No se sabe dónde acaba la clave. Si se adivina, puede quedar un trozo o pasar por otro repo."""
        for escrita in (
            "https://ana:cla/ve@github.com/x/y",
            "https://ana:7abc#de@github.com/x/y",
            "https://ana:#7cla@github.com/x/y",
            "https://ana:c@la/ve@github.com/x/y",
            "https://ana:99999/cla@github.com/x/y",
            "https://ana:cla/ve@github.com/x/tree/@otro.pe/x/y",
        ):
            self.assertTrue(clave_cortada(escrita), escrita)
            self.assertEqual(sin_clave(escrita), "https://…")
        for escrita in ("ssh://git:7abc/def@github.com/x/y", "ssh://ana@casa.pe:7abc/def@github.com/x/y"):
            self.assertEqual(sin_clave(escrita), "ssh://…")

    def test_inside_a_text_an_address_ends_at_the_first_space(self) -> None:
        for escrito, limpio in (
            ("[x] https://ana:clave@github.com/x/y listo", "[x] https://github.com/x/y listo"),
            ("https://ci.pe falló: avisar a ana@pe", "https://ci.pe falló: avisar a ana@pe"),
            ("[CI](https://ci.pe)[@ana](https://pe/ana)", "[CI](https://ci.pe)[@ana](https://pe/ana)"),
            ("[https://a.pe](https://ana:clave@a.pe)", "[https://a.pe](https://a.pe)"),
            ("https://a.pe,https://ana:clave@a.pe/2", "https://a.pe,https://a.pe/2"),
            ("https://a.pe,MAL,ana@pe,https://b.pe,eva@pe", "https://a.pe,MAL,ana@pe,https://b.pe,eva@pe"),
            ("https://ana:2026;clave@a.pe/1", "https://a.pe/1"),
            ("smb://CASA;ana:clave@nas/x", "smb://nas/x"),
            ("smb://CASA;ana@casa.pe:clave@nas/x", "smb://nas/x"),
            ("a" * 50_000, "a" * 50_000),  # y sin tardar
        ):
            self.assertEqual(datos_sin_clave({"curl": [escrito]}), {"curl": [limpio]})
        for campo in ("url", "REPO_URL", "repoUrl"):  # aquí el valor entero es la dirección
            self.assertEqual(datos_sin_clave({campo: "https://Ana Luz:cl@a.pe"}), {campo: "https://a.pe"})


class CredentialsInRepoLinksTests(IsolatedAsyncioTestCase):
    """Contra un Foundry de mentira que guarda lo que se le manda y devuelve lo que ya tenía."""

    def setUp(self) -> None:
        self.enviado: list[str] = []
        self.guardado: list[dict[str, Any]] = []

        def foundry(r: httpx.Request) -> httpx.Response:
            self.enviado.append(f"{r.url} {r.content.decode()}")
            aporte = r.method == "POST" and r.url.path.endswith("/comments")
            return httpx.Response(200, json={"id": "c1"} if aporte else self.guardado)

        self.client = FoundryClient("https://foundry.test/api/v1")
        self.client._c = httpx.AsyncClient(transport=httpx.MockTransport(foundry))
        self.client.token = "x"
        for parche in (
            patch("foundry_mcp.server._prepare", return_value=self.client),
            patch("foundry_mcp.server._agent_source", return_value="codex"),
        ):
            parche.start()
            self.addCleanup(parche.stop)
        self.ctx: Any = object()

    async def test_the_second_report_with_the_same_address_is_recorded(self) -> None:
        """Se comparaba con la clave puesta, no coincidía, y el avance se perdía con un 400."""
        self.guardado = [{"id": "rl1", "url": URL}, {"id": "rl2", "url": "https://github.com/x/z"}]
        await server.report_progress(self.ctx, "ini", "t1", "avance", repo_url=CON_CLAVE)
        await server.record_decision(self.ctx, "ini", "t1", "Elegí A", repo_url=CON_CLAVE)
        self.assertEqual([e for e in self.enviado if "repo-links {" in e], [])
        self.assertIn(URL, self.enviado[1])
        self.assertIn('"rl1"', self.enviado[-1])  # la suya, no la última

    async def test_it_never_leaves_this_machine(self) -> None:
        await server.link_repo(self.ctx, "ini", "t1", CON_CLAVE, title=f"Ver {CON_CLAVE}")
        await server.report_verification(self.ctx, "ini", "t1", "ok", url=CON_CLAVE)
        pasos = [f"[x] {CON_CLAVE}"]
        await server.report_progress(self.ctx, "ini", "t1", "x", checklist=pasos, repo_url=CON_CLAVE)
        await server.add_task_entry(self.ctx, "ini", "t1", "x", meta={"mas": [{"url": CON_CLAVE}]})
        out = await server.add_space_repos(self.ctx, "a1", [CON_CLAVE, PARTIDA])
        self.assertEqual((out["added"], [e["url"] for e in out["errors"]]), ([URL], ["https://…"]))
        with self.assertRaises(FoundryError):
            await server.link_repo(self.ctx, "ini", "t1", PARTIDA)
        self.assertIn("acme/repo", str(self.enviado))
        self.assertNotIn("inventada", f"{self.enviado}{out}")

    async def test_only_the_link_asked_for_is_removed(self) -> None:
        """Una con la clave partida no pasa por otra, y dos ocultas no se quitan a la vez."""
        ocultas = ("https://…", "https://git@…", PARTIDA)
        for url in ocultas:
            with self.assertRaises(FoundryError):
                await server.link_repo(self.ctx, "ini", "t1", url)
        self.guardado = [
            {"id": "r1", "url": "https://ana:pa/ss@git.local/x/y/tree/@github.com/x/y"},
            {"id": "r2", "url": PARTIDA},
            {"id": "r3", "url": "https://github.com/x/y"},
        ]
        await server.unlink_repo(self.ctx, "ini", "t1", "https://github.com/x/y")
        for url in ocultas:
            with self.assertRaises(FoundryError):
                await server.unlink_repo(self.ctx, "ini", "t1", url)
            with self.assertRaises(FoundryError):
                await server.remove_space_repo(self.ctx, "a1", url)
        rutas = [e.split()[0] for e in self.enviado]
        borrados = [r.rpartition("/")[2] for r in rutas if "repo-links/" in r or "repos/" in r]
        self.assertEqual(borrados, ["r3"])

    async def test_an_old_one_is_not_shown_to_the_agent(self) -> None:
        self.guardado = [
            {"id": "r1", "url": CON_CLAVE},
            {"id": "r2", "url": PARTIDA},
        ]
        salidas = [
            await server.get_repo_links(self.ctx, "ini", "t1"),
            await server.link_repo(self.ctx, "ini", "t1", URL),
            await server.unlink_repo(self.ctx, "ini", "t1", URL),
            await server.list_space_repos(self.ctx, "a1"),
            await server.add_space_repos(self.ctx, "a1", [URL]),
            await server.remove_space_repo(self.ctx, "a1", "r2"),
        ]
        self.assertNotIn("inventada", str(salidas))
        self.assertEqual(salidas[4]["already"], [URL])  # type: ignore[call-overload]
        # De un comentario se limpian sus datos; el texto lo escribió alguien y se lee tal cual.
        self.guardado = [
            {"content": CON_CLAVE, "meta": {"repo_url": CON_CLAVE}},
            {"content": "x", "meta": None},
        ]
        con_datos, sin_datos = await server.get_task_comments(self.ctx, "ini", "t1")
        self.assertEqual((con_datos["content"], con_datos["meta"]), (CON_CLAVE, {"repo_url": URL}))
        self.assertIsNone(sin_datos["meta"])
        self.guardado = [{"field": "repo_link", "from_value": None, "to_value": f"commit:{PARTIDA}"}]
        [entrada] = await server.get_task_history(self.ctx, "ini", "t1")
        self.assertEqual((entrada["from_value"], entrada["to_value"]), (None, "commit:https://…"))


if __name__ == "__main__":
    import unittest

    unittest.main()
