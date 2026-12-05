"""FNV-508: el nombre de un adjunto llega con sus tildes (`filename*`), no el respaldo ASCII."""

from __future__ import annotations

from unittest import TestCase

from foundry_mcp.foundry import _filename_from_disposition


class FilenameFromDispositionTests(TestCase):
    def test_prefiere_el_nombre_real_de_filename_estrella(self) -> None:
        # La cabecera tal cual la arma Foundry (`infrastructure/files/disposition.py`).
        value = "inline; filename=\"reunin.md\"; filename*=UTF-8''reuni%C3%B3n.md"
        self.assertEqual(_filename_from_disposition(value), "reunión.md")

    def test_tambien_si_es_una_descarga_y_con_espacios_y_comillas(self) -> None:
        value = (
            "attachment; filename=\"Acta de la reunin.pdf\"; "
            "filename*=UTF-8''Acta%20de%20la%20%22reuni%C3%B3n%22.pdf"
        )
        self.assertEqual(_filename_from_disposition(value), 'Acta de la "reunión".pdf')

    def test_filename_estrella_con_idioma_y_en_minusculas(self) -> None:
        value = "inline; FILENAME*=utf-8'es'diagn%C3%B3stico.png"
        self.assertEqual(_filename_from_disposition(value), "diagnóstico.png")

    def test_filename_estrella_primero_en_la_cabecera(self) -> None:
        value = "inline; filename*=UTF-8''se%C3%B1al.txt; filename=\"seal.txt\""
        self.assertEqual(_filename_from_disposition(value), "señal.txt")

    def test_charset_desconocido_cae_al_respaldo(self) -> None:
        value = "inline; filename=\"reunin.md\"; filename*=NO-EXISTE''reuni%C3%B3n.md"
        self.assertEqual(_filename_from_disposition(value), "reunin.md")

    def test_bytes_que_no_son_utf8_caen_al_respaldo(self) -> None:
        value = "inline; filename=\"reunin.md\"; filename*=UTF-8''reuni%F3n.md"
        self.assertEqual(_filename_from_disposition(value), "reunin.md")

    def test_valor_extendido_mal_formado_cae_al_respaldo(self) -> None:
        value = "inline; filename=\"reunin.md\"; filename*=reuni%C3%B3n.md"
        self.assertEqual(_filename_from_disposition(value), "reunin.md")

    def test_solo_filename_entre_comillas_como_antes(self) -> None:
        self.assertEqual(_filename_from_disposition('attachment; filename="foo.png"'), "foo.png")

    def test_solo_filename_sin_comillas_como_antes(self) -> None:
        self.assertEqual(_filename_from_disposition("attachment; filename=foo.png"), "foo.png")

    def test_sin_cabecera_o_sin_nombre(self) -> None:
        self.assertIsNone(_filename_from_disposition(None))
        self.assertIsNone(_filename_from_disposition(""))
        self.assertIsNone(_filename_from_disposition("inline"))
