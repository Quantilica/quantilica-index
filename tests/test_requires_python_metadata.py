"""`data-requires-python` sai do `Requires-Python` do METADATA da release."""

from __future__ import annotations

import re
import urllib.error
import urllib.request

import gen_pip_index as gen
import pytest

REGISTRO_ANAC = '[anac]\ndocs_pasta = "aviacao"\n'
REGISTRO_COM_PYTHON = REGISTRO_ANAC + 'requires_python = ">=3.11"\n'

WHEEL = "anac_fetcher-1.2.3-py3-none-any.whl"
SDIST = "anac_fetcher-1.2.3.tar.gz"
BASE = "https://exemplo/v1.2.3"


def _asset(nome: str) -> dict:
    return {"name": nome, "browser_download_url": f"{BASE}/{nome}"}


def _release(metadata: bytes | None, *, sdist: bool = True) -> dict:
    assets = [_asset(WHEEL)]
    if metadata is not None:
        assets.append(_asset(WHEEL + ".metadata"))
    if sdist:
        assets.append(_asset(SDIST))
    return {"assets": assets}


def _url_metadata() -> str:
    return f"{BASE}/{WHEEL}.metadata"


class _RespostaBytes:
    """Resposta mínima do `urlopen` para o `.metadata` (bytes, sem JSON)."""

    def __init__(self, dados: bytes, status: int = 200):
        self._dados = dados
        self.status = status
        self.headers: dict[str, str] = {}

    def read(self) -> bytes:
        return self._dados

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def gerador(tmp_path, monkeypatch):
    """Gera o índice com releases falsas e um `urlopen` que só serve metadata."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gen, "REGISTRO_TOML", tmp_path / "registro.toml")
    (tmp_path / "public").mkdir()
    baixados: list[str] = []
    respostas: dict[str, bytes | Exception] = {}

    def falso_urlopen(req, timeout=None):
        url = req.full_url if isinstance(req, urllib.request.Request) else req
        baixados.append(url)
        resposta = respostas[url]
        if isinstance(resposta, Exception):
            raise resposta
        return _RespostaBytes(resposta)

    monkeypatch.setattr(gen.urllib.request, "urlopen", falso_urlopen)

    def gerar(
        registro_toml: str,
        releases: list[dict],
        metadados: dict[str, bytes | Exception] | None = None,
    ) -> str:
        (tmp_path / "registro.toml").write_text(registro_toml, encoding="utf-8")
        respostas.clear()
        respostas.update(metadados or {})
        monkeypatch.setattr(gen, "fetch_releases", lambda repo, token=None: releases)
        # `OUTROS_PACOTES` foi lido na definição do dataclass; o registro
        # explícito com `outros=()` deixa só o fetcher do TOML no teste.
        registro = gen.carrega_registro()
        gen.generate_index(gen.Registro(registro.fetchers, outros=()))
        return (
            tmp_path / "public" / "simple" / "anac-fetcher" / "index.html"
        ).read_text()

    gerar.baixados = baixados  # type: ignore[attr-defined]
    return gerar


def link_de(html: str, nome: str) -> str:
    m = re.search(rf'<a href="[^"]*{re.escape(nome)}[^"]*"[^>]*>', html)
    assert m, nome
    return m.group(0)


def test_metadata_com_requires_python_vale_para_wheel_e_sdist(gerador):
    meta = (
        b"Metadata-Version: 2.1\nName: anac-fetcher\nVersion: 1.2.3\n"
        b"Requires-Python: >=3.12\n"
    )
    html = gerador(REGISTRO_ANAC, [_release(meta)], {_url_metadata(): meta})
    for nome in (WHEEL, SDIST):
        assert 'data-requires-python="&gt;=3.12"' in link_de(html, nome)
    assert gerador.baixados == [_url_metadata()]


def test_metadata_sem_requires_python_nao_emite_o_atributo(gerador):
    meta = b"Metadata-Version: 2.1\nName: anac-fetcher\nVersion: 1.2.3\n"
    html = gerador(REGISTRO_ANAC, [_release(meta)], {_url_metadata(): meta})
    assert "data-requires-python" not in html


def test_release_sem_metadata_nao_emite_o_atributo(gerador):
    html = gerador(REGISTRO_ANAC, [_release(None)])
    assert "data-requires-python" not in html
    assert gerador.baixados == []


def test_registro_tem_precedencia_sobre_o_metadata(gerador):
    meta = (
        b"Metadata-Version: 2.1\nName: anac-fetcher\nVersion: 1.2.3\n"
        b"Requires-Python: >=3.12\n"
    )
    html = gerador(REGISTRO_COM_PYTHON, [_release(meta)], {_url_metadata(): meta})
    for nome in (WHEEL, SDIST):
        assert 'data-requires-python="&gt;=3.11"' in link_de(html, nome)
    # O registro declarado vence sem baixar o METADATA.
    assert gerador.baixados == []


def test_requires_python_do_metadata_e_escapado_no_html(gerador):
    meta = (
        b"Metadata-Version: 2.1\nName: anac-fetcher\nVersion: 1.2.3\n"
        b"Requires-Python: >=3.12,<3.14\n"
    )
    html = gerador(REGISTRO_ANAC, [_release(meta)], {_url_metadata(): meta})
    assert 'data-requires-python="&gt;=3.12,&lt;3.14"' in link_de(html, WHEEL)


def test_falha_ao_baixar_metadata_aborta_o_build(gerador, monkeypatch):
    monkeypatch.setattr(gen.time, "sleep", lambda s: None)
    with pytest.raises(gen.ErroConsultaReleases, match="metadata"):
        gerador(
            REGISTRO_ANAC,
            [_release(b"")],
            {_url_metadata(): urllib.error.URLError("fora do ar")},
        )
    assert gerador.baixados == [_url_metadata()] * gen.TENTATIVAS
