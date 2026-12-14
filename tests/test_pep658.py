"""PEP 658/714: `<wheel>.metadata` ao lado do wheel e `data-core-metadata` no link."""

from __future__ import annotations

import functools
import hashlib
import http.server
import re
import shutil
import subprocess
import threading
import zipfile
from pathlib import Path

import backfill_metadata
import core_metadata
import gen_pip_index as gen
import pytest

REGISTRO = '[demo]\ndocs_pasta = "demo"\n'


def faz_wheel(pasta: Path, nome: str = "demo_fetcher", versao: str = "1.0.0") -> Path:
    """Um wheel mínimo e válido (zip com `.dist-info/METADATA`, `WHEEL` e `RECORD`)."""
    wheel = pasta / f"{nome}-{versao}-py3-none-any.whl"
    dist = f"{nome}-{versao}.dist-info"
    metadata = (
        f"Metadata-Version: 2.1\nName: {nome.replace('_', '-')}\nVersion: {versao}\n"
        "Requires-Python: >=3.12\n"
    )
    with zipfile.ZipFile(wheel, "w") as z:
        z.writestr(f"{nome}/__init__.py", "")
        z.writestr(f"{dist}/METADATA", metadata)
        z.writestr(
            f"{dist}/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        z.writestr(f"{dist}/RECORD", "")
    return wheel


def sha(dados: bytes) -> str:
    return hashlib.sha256(dados).hexdigest()


def asset(nome: str, base: str, dados: bytes | None = None) -> dict:
    out = {"name": nome, "browser_download_url": f"{base}/{nome}"}
    if dados is not None:
        out["digest"] = "sha256:" + sha(dados)
    return out


def test_extrai_metadata_do_wheel_sem_alterar_os_bytes(tmp_path):
    wheel = faz_wheel(tmp_path)
    dados = core_metadata.extrai_metadata(wheel)
    assert dados.startswith(b"Metadata-Version: 2.1\nName: demo-fetcher\n")
    destino, valor = core_metadata.grava_metadata(wheel)
    assert destino.name == wheel.name + ".metadata"
    assert destino.read_bytes() == dados
    assert valor == "sha256=" + sha(dados)


def test_wheel_sem_metadata_ou_nao_zip_e_erro(tmp_path):
    vazio = tmp_path / "x-1-py3-none-any.whl"
    with zipfile.ZipFile(vazio, "w") as z:
        z.writestr("x/__init__.py", "")
    with pytest.raises(core_metadata.ErroWheelSemMetadata):
        core_metadata.extrai_metadata(vazio)
    texto = tmp_path / "y-1-py3-none-any.whl"
    texto.write_text("não é zip")
    with pytest.raises(core_metadata.ErroWheelSemMetadata):
        core_metadata.extrai_metadata(texto)
    # `METADATA` aninhado (vendorizado) não conta: só o da raiz do wheel.
    aninhado = tmp_path / "z-1-py3-none-any.whl"
    with zipfile.ZipFile(aninhado, "w") as z:
        z.writestr("z/vendor/a-1.dist-info/METADATA", "x")
    with pytest.raises(core_metadata.ErroWheelSemMetadata):
        core_metadata.extrai_metadata(aninhado)


@pytest.fixture
def gerador(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(gen, "OUTROS_PACOTES", [])
    monkeypatch.setattr(gen, "REGISTRO_TOML", tmp_path / "registro.toml")
    (tmp_path / "public").mkdir()
    (tmp_path / "registro.toml").write_text(REGISTRO, encoding="utf-8")
    # O gerador também baixa o METADATA para o `Requires-Python`; aqui o foco é
    # o `data-core-metadata`, então o download não faz rede e devolve vazio.
    monkeypatch.setattr(gen, "baixa_metadata", lambda url: b"")

    def gerar(releases: list[dict]) -> str:
        monkeypatch.setattr(gen, "fetch_releases", lambda repo, token=None: releases)
        gen.generate_index()
        return (tmp_path / "public/simple/demo-fetcher/index.html").read_text()

    return gerar


def link_de(html: str, nome: str) -> str:
    m = re.search(rf'<a href="[^"]*{re.escape(nome)}[^"]*"[^>]*>', html)
    assert m, nome
    return m.group(0)


def test_link_do_wheel_ganha_core_metadata_com_o_hash_do_asset(gerador, tmp_path):
    wheel = faz_wheel(tmp_path)
    meta, valor = core_metadata.grava_metadata(wheel)
    base = "https://exemplo/v1.0.0"
    release = {
        "assets": [
            asset(wheel.name, base, wheel.read_bytes()),
            asset(wheel.name + ".metadata", base, meta.read_bytes()),
            asset("demo_fetcher-1.0.0.tar.gz", base),
        ]
    }
    html = gerador([release])
    link = link_de(html, wheel.name)
    assert f'data-core-metadata="{valor}"' in link
    assert f'data-dist-info-metadata="{valor}"' in link
    assert f"#sha256={sha(wheel.read_bytes())}" in link
    # O `.metadata` não vira link de arquivo, e o sdist não ganha o atributo.
    assert html.count("<a href=") == 2
    assert "data-core-metadata" not in link_de(html, "demo_fetcher-1.0.0.tar.gz")


def test_sem_asset_metadata_o_link_fica_como_antes(gerador):
    base = "https://exemplo/v0.9.0"
    html = gerador([{"assets": [asset("demo_fetcher-0.9.0-py3-none-any.whl", base)]}])
    assert "data-core-metadata" not in html
    assert "data-dist-info-metadata" not in html


def test_metadata_sem_digest_usa_true_e_endereco_diferente_nao_vale(gerador):
    nome = "demo_fetcher-1.0.0-py3-none-any.whl"
    base = "https://exemplo/v1"
    sem_digest = {"assets": [asset(nome, base), asset(nome + ".metadata", base)]}
    assert 'data-core-metadata="true"' in gerador([sem_digest])
    # Endereço do `.metadata` que não é o do wheel + ".metadata": o atributo
    # mentiria (o instalador pediria um arquivo que não existe).
    torto = asset(nome + ".metadata", base)
    torto["browser_download_url"] = "https://exemplo/outro/" + nome + ".metadata"
    assert "data-core-metadata" not in gerador([{"assets": [asset(nome, base), torto]}])


def test_core_metadata_convive_com_requires_python(gerador, tmp_path):
    (tmp_path / "registro.toml").write_text(
        REGISTRO + 'requires_python = ">=3.12"\n', encoding="utf-8"
    )
    nome = "demo_fetcher-1.0.0-py3-none-any.whl"
    base = "https://exemplo/v1"
    meta = b"Metadata-Version: 2.1\n"
    release = {"assets": [asset(nome, base), asset(nome + ".metadata", base, meta)]}
    link = link_de(gerador([release]), nome)
    assert 'data-requires-python="&gt;=3.12"' in link
    assert f'data-core-metadata="sha256={sha(meta)}"' in link


def test_backfill_lista_so_wheels_sem_metadata_irmao():
    base = "https://exemplo"
    com = {
        "tag_name": "v2",
        "assets": [
            asset("a-2-py3-none-any.whl", base),
            asset("a-2-py3-none-any.whl.metadata", base),
        ],
    }
    sem = {
        "tag_name": "v1",
        "assets": [asset("a-1-py3-none-any.whl", base), asset("a-1.tar.gz", base)],
    }
    achados = backfill_metadata.pendentes([com, sem])
    assert [(tag, a["name"]) for tag, a in achados] == [("v1", "a-1-py3-none-any.whl")]


# ---- uv de verdade


class _Servidor(http.server.ThreadingHTTPServer):
    pedidos: list[tuple[str, str]]


def _sobe_servidor(raiz: Path) -> tuple[_Servidor, str]:
    pedidos: list[tuple[str, str]] = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):  # silencioso
            pass

        def do_GET(self):
            pedidos.append(("GET", self.path))
            super().do_GET()

    servidor = _Servidor(
        ("127.0.0.1", 0), functools.partial(Handler, directory=str(raiz))
    )
    servidor.pedidos = pedidos
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    return servidor, f"http://127.0.0.1:{servidor.server_address[1]}"


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv não está no PATH")
def test_uv_lock_le_o_metadata_sem_baixar_o_wheel(tmp_path, monkeypatch):
    """`uv lock` contra o índice gerado pede o `.metadata`, não o wheel inteiro."""
    arquivos = tmp_path / "servidor" / "files"
    arquivos.mkdir(parents=True)
    wheel = faz_wheel(arquivos)
    meta, _ = core_metadata.grava_metadata(wheel)
    servidor, url = _sobe_servidor(tmp_path / "servidor")
    try:
        base = f"{url}/files"
        release = {
            "assets": [
                asset(wheel.name, base, wheel.read_bytes()),
                asset(wheel.name + ".metadata", base, meta.read_bytes()),
            ]
        }
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(gen, "OUTROS_PACOTES", [])
        monkeypatch.setattr(gen, "REGISTRO_TOML", tmp_path / "registro.toml")
        (tmp_path / "registro.toml").write_text(REGISTRO, encoding="utf-8")
        (tmp_path / "public").mkdir()
        monkeypatch.setattr(gen, "fetch_releases", lambda repo, token=None: [release])
        gen.generate_index()
        simple = tmp_path / "servidor" / "simple" / "demo-fetcher"
        simple.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(tmp_path / "public" / "simple" / "demo-fetcher", simple)
        shutil.copy(
            tmp_path / "public" / "simple" / "index.html", simple.parent / "index.html"
        )

        projeto = tmp_path / "projeto"
        projeto.mkdir()
        (projeto / "pyproject.toml").write_text(
            '[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.12"\n'
            'dependencies = ["demo-fetcher"]\n'
        )
        r = subprocess.run(
            [
                "uv", "lock", "--default-index", f"{url}/simple/",
                "--cache-dir", str(tmp_path / "cache"), "--no-config",
            ],
            cwd=projeto, capture_output=True, text=True, timeout=120,
        )  # fmt: skip
        assert r.returncode == 0, r.stderr
    finally:
        servidor.shutdown()
    caminhos = [p for _, p in servidor.pedidos]
    assert f"/files/{wheel.name}.metadata" in caminhos
    assert f"/files/{wheel.name}" not in caminhos, caminhos
