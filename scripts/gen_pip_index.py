#!/usr/bin/env python3
"""Gera índice estático de pacotes Python PEP 503 a partir do GitHub Releases.

PEP 658/714 (Core Metadata sem baixar o wheel): os arquivos moram nas releases do
GitHub, e o `<wheel>.metadata` tem de estar no mesmo endereço do wheel mais
`.metadata`. Por isso o `METADATA` é publicado como asset da própria release
(`<wheel>.metadata`, gravado pelo workflow de release com `core_metadata.py` ou
pelo `backfill_metadata.py`) e este gerador só aponta para ele: o link do wheel
ganha `data-core-metadata="sha256=<hex>"` (e o legado `data-dist-info-metadata`)
quando a release traz o asset irmão. Wheel de release antiga, sem o asset, fica
sem o atributo, como sempre foi.

O `data-requires-python` dos arquivos da release mais recente sai do
`Requires-Python` do mesmo `METADATA` quando o `registro.toml` não declara o
valor: o sdist usa o do wheel da mesma release (é a mesma versão), e release
sem o asset `.metadata` fica sem o atributo, como antes.
"""

from __future__ import annotations

import functools
import html
import json
import os
import re
import sys
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from email.parser import BytesHeaderParser
from pathlib import Path

ORG_NAME = "Quantilica"
RAIZ = Path(__file__).resolve().parents[1]
PUBLIC_DIR = Path("public")
SIMPLE_DIR = PUBLIC_DIR / "simple"
# Fatos do ecossistema (um id por seção). É dele que sai a lista de fetchers.
REGISTRO_TOML = RAIZ / "registro.toml"

# Pacotes que não são fetcher, logo não têm seção no `registro.toml`, mas moram
# no índice. `bcb-sgs-sql` e `sidra-sql` estão depreciados (substituídos por
# `quantilica-sql`), mas continuam aqui: o índice é montado a partir das
# releases de cada repositório, e tirá-los da lista apagaria do índice as
# versões já publicadas.
OUTROS_PACOTES = [
    "bcb-sgs-sql",
    "quantilica-analytics",
    "quantilica-catalog",
    "quantilica-sql",
    "sidra-sql",
]

# Renome `sidra-fetcher` -> `ibge-sidra-fetcher` (13/11/2026), sem módulo de
# compatibilidade. Os dois nomes ficam no índice:
# - `sidra-fetcher` é congelado: só as wheels antigas (`sidra_fetcher-*`);
# - `ibge-sidra-fetcher` recebe as novas (`ibge_sidra_fetcher-*`).
# As releases moram no mesmo repositório. Enquanto o GitHub não o renomeia, ele
# se chama `sidra-fetcher`; depois, `sidra-fetcher` redireciona para o nome novo
# e devolve as mesmas releases, por isso o filtro pelo nome do arquivo (PEP 427)
# é o que separa os dois pacotes.
#
# Nada disso é escrito à mão: o `historico` do `registro.toml` diz quais
# distribuições e repositórios o fetcher já teve, e `Registro` deriva daí os
# repositórios a consultar, o prefixo dos arquivos de cada nome e os apelidos
# do `sources.json`.


@dataclass(frozen=True)
class Fetcher:
    """Um fetcher do registro: o que o índice precisa saber dele."""

    id: str
    distribution: str
    repo: str  # nome do repositório atual (sem o dono)
    aliases: tuple[str, ...] = ()
    # (distribuição, repositório, id) anteriores, do mais antigo ao mais recente.
    historico: tuple[tuple[str, str, str], ...] = ()
    # Obrigatório de Python (specifiers PEP 440) dos metadados do pacote, quando
    # conhecido: hoje declarado no `registro.toml` (e aceito do registro
    # publicado, para quando o export passar a trazê-lo do pyproject). O índice
    # o põe em `data-requires-python` dos arquivos da release mais recente da
    # distribuição atual (as antigas ficam como sempre foram instaláveis). Sem
    # a declaração, o valor sai do `Requires-Python` do METADATA da release.
    requires_python: str | None = None


def normaliza_arquivo(distribution: str) -> str:
    """Prefixo do nome de arquivo (PEP 427) de uma distribuição: `a-b` vira `a_b`."""
    return re.sub(r"[-_.]+", "_", distribution).lower()


@dataclass(frozen=True)
class Registro:
    """Os fetchers do `registro.toml`, com o que o registro publicado acrescenta."""

    fetchers: tuple[Fetcher, ...]
    outros: tuple[str, ...] = tuple(OUTROS_PACOTES)

    @property
    def fetchers_por_distribuicao(self) -> list[str]:
        """Distribuições atuais e anteriores dos fetchers, sem repetir, em ordem."""
        nomes: set[str] = set()
        for f in self.fetchers:
            nomes.add(f.distribution)
            nomes.update(d for d, _, _ in f.historico)
        return sorted(nomes)

    @property
    def pacotes(self) -> list[str]:
        """Todo pacote do índice: fetchers (atuais e do histórico) e os demais."""
        pacotes = self.fetchers_por_distribuicao
        return pacotes + sorted(set(self.outros) - set(pacotes))

    @property
    def repos_do_pacote(self) -> dict[str, list[str]]:
        """Repositórios a consultar por pacote, o atual primeiro e depois os antigos."""
        out: dict[str, list[str]] = {}
        for f in self.fetchers:
            candidatos = [f.repo]
            candidatos += [r for _, r, _ in reversed(f.historico)]
            candidatos = list(dict.fromkeys(candidatos))
            if candidatos != [f.distribution]:
                out[f.distribution] = candidatos
        return out

    @property
    def prefixo_de_arquivo(self) -> dict[str, str]:
        """Prefixo do arquivo de cada nome de um fetcher cuja distribuição mudou."""
        out: dict[str, str] = {}
        for f in self.fetchers:
            antigas = [d for d, _, _ in f.historico if d != f.distribution]
            if not antigas:
                continue
            for dist in (f.distribution, *antigas):
                out[dist] = normaliza_arquivo(dist) + "-"
        return out

    @property
    def apelidos_de_fonte(self) -> dict[str, str]:
        """Apelidos do `sources.json` que não saem do nome do repositório.

        Só os fetchers renomeados: um `quantilica install sidra` (ou `ibge`) de
        um cli antigo, que lê este arquivo, passa a instalar o pacote renomeado
        em vez de congelar na última wheel antiga. Os ids anteriores (`historico`)
        e os apelidos do registro apontam para a distribuição atual.
        """
        out: dict[str, str] = {}
        for f in self.fetchers:
            if not f.historico:
                continue
            nomes = [i for _, _, i in f.historico] + list(f.aliases)
            for nome in nomes:
                if nome != f.id:
                    out.setdefault(nome, f.distribution)
        return out

    @property
    def requires_python_por_distribuicao(self) -> dict[str, str]:
        """`requires_python` por distribuição atual, quando conhecido.

        Vale só para a distribuição atual de cada id: as distribuições do
        `historico` ficam congeladas e as wheels antigas podem exigir outro
        Python. Primeira declaração vence (ids saem em ordem de `sorted`).
        """
        out: dict[str, str] = {}
        for f in self.fetchers:
            if f.requires_python:
                out.setdefault(f.distribution, f.requires_python)
        return out


def _nome_do_repo(repo: str) -> str:
    """`Quantilica/sidra-fetcher` ou a URL do GitHub -> `sidra-fetcher`."""
    return repo.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")


def _historico_de(fid: str, bruto: object) -> tuple[tuple[str, str, str], ...]:
    """`historico` do TOML como (distribuição, repositório, id).

    Entrada malformada (sem chave, tipo errado) é pulada com aviso: o índice de
    pacotes não cai por causa dela. `valida_registro.py` é quem a reprova.
    """
    if bruto is None:
        return ()
    if not isinstance(bruto, list):
        print(f"::warning::[{fid}].historico ignorado: esperava uma lista de tabelas")
        return ()
    out = []
    for i, h in enumerate(bruto):
        try:
            out.append((h["distribution"].lower(), _nome_do_repo(h["repo"]), h["id"]))
        except (KeyError, TypeError, AttributeError) as exc:
            print(f"::warning::[{fid}].historico[{i}] ignorado: {exc!r}")
    return tuple(out)


def _texto_opcional(fid: str, campo: str, bruto: object) -> str | None:
    """Um campo de texto opcional de uma seção, ou None com aviso se inválido."""
    if bruto is None:
        return None
    if isinstance(bruto, str) and bruto.strip():
        return bruto
    print(f"::warning::[{fid}].{campo} ignorado: esperava uma string não vazia")
    return None


class ErroRegistroInvalido(Exception):
    """O `registro.toml` (ou o registro publicado) declara algo que o índice não aceita.

    O build aborta: um `data-requires-python` sem specifiers PEP 440 válidos
    (ex.: `"3.12"`, sem operador) deixa o pacote ininstalável pelo pip.
    """


@functools.cache
def _ferramentas_specifier() -> tuple[type, type] | None:
    """`(SpecifierSet, InvalidSpecifier)` do `packaging`, ou None sem ele.

    O gerador roda em python puro (sem garantia do `packaging`); sem ele, a
    conferência é pulada com aviso e a validação estrutural de tipo segue.
    """
    try:
        from packaging.specifiers import InvalidSpecifier, SpecifierSet
    except ImportError:
        return None
    return SpecifierSet, InvalidSpecifier


def _confere_requires_python(fid: str, valor: str) -> None:
    """Um `requires_python` tem que ser um `SpecifierSet` (PEP 440) válido.

    Raises:
        ErroRegistroInvalido: valor que o pip recusaria — o build aborta com a
            mensagem do `packaging`.
    """
    ferramentas = _ferramentas_specifier()
    if ferramentas is None:
        print(
            "::warning::packaging ausente: requires_python não foi conferido "
            "contra os specifiers PEP 440."
        )
        return
    SpecifierSet, InvalidSpecifier = ferramentas
    try:
        SpecifierSet(valor)
    except InvalidSpecifier as exc:
        raise ErroRegistroInvalido(
            f"[{fid}] requires_python inválido ({valor!r}): {exc} — "
            "declare specifiers PEP 440 (ex.: '>=3.12')"
        ) from exc


def carrega_registro(
    toml_path: Path | None = None, registry_path: Path | None = None
) -> Registro:
    """Lê o `registro.toml` e, se existir, o `registry.json` publicado.

    Os ids vêm só do TOML. O registro publicado (a saída de `build_registry.py`,
    ou a versão anterior dele) acrescenta o que o TOML não sabe: a distribuição
    e o repositório atuais e os apelidos. Sem ele, vale a regra
    `<id>-fetcher` para a distribuição e o repositório.

    Raises:
        OSError, tomllib.TOMLDecodeError: `registro.toml` ilegível ou inválido.
    """
    toml_path = toml_path or REGISTRO_TOML
    registry_path = registry_path or (PUBLIC_DIR / "registry.json")
    declarado = tomllib.loads(toml_path.read_text(encoding="utf-8"))

    publicado: dict[str, dict] = {}
    if registry_path.is_file():
        try:
            doc = json.loads(registry_path.read_text(encoding="utf-8"))
            publicado = {f["id"]: f for f in doc["fetchers"]}
        except (ValueError, KeyError, TypeError) as exc:
            print(
                f"::warning::{registry_path} inválido ({exc}); "
                "valem a regra <id>-fetcher e o historico."
            )

    fetchers = []
    for fid in sorted(declarado):
        secao = declarado[fid] if isinstance(declarado[fid], dict) else {}
        pub = publicado.get(fid, {})
        dist = pub.get("distribution") or f"{fid}-fetcher"
        repo = _nome_do_repo(pub["repo"]) if pub.get("repo") else dist
        historico = _historico_de(fid, secao.get("historico"))
        requires_python = _texto_opcional(
            fid, "requires_python", secao.get("requires_python")
        )
        if requires_python is None:
            # Fallback: o registro publicado pode um dia trazer o que ele lê
            # do pyproject do fetcher (specifiers reais dos metadados).
            requires_python = _texto_opcional(
                fid, "requires_python", pub.get("requires_python")
            )
        if requires_python is not None:
            _confere_requires_python(fid, requires_python)
        fetchers.append(
            Fetcher(
                id=fid,
                distribution=dist.lower(),
                repo=repo,
                aliases=tuple(pub.get("aliases") or ()),
                historico=historico,
                requires_python=requires_python,
            )
        )
    return Registro(tuple(fetchers))


def asset_do_pacote(
    pkg_name: str, asset_name: str, prefixos: dict[str, str] | None = None
) -> bool:
    """Diz se o arquivo pertence ao pacote (só filtra os pacotes renomeados)."""
    prefixo = (prefixos or {}).get(pkg_name)
    return prefixo is None or asset_name.startswith(prefixo)


class ErroConsultaReleases(Exception):
    """Falha ao consultar as releases de um repositório na API do GitHub.

    O chamador deve abortar o build: um índice publicado sem os arquivos de um
    pacote seria pior que nenhum (o cli trataria o pacote como desatualizado).
    """


class ErroRepositorioAusente(ErroConsultaReleases):
    """O repositório responde 404: não há releases dele para nós.

    Tratado como aviso pelo gerador (o pacote sai do índice), não como aborto:
    repositório renomeado, arquivado ou temporariamente sem acesso público
    não justifica derrubar o índice dos demais.
    """


class ErroLeituraMetadata(ErroConsultaReleases):
    """Falha ao baixar o `.metadata` de um arquivo da release.

    O build aborta: publicar o índice sem o `data-requires-python` (ou com um
    valor errado) deixaria o pip resolver o pacote para a versão de Python
    errada em silêncio.
    """


class _Falha5xx(Exception):
    """Status 5xx devolvido em resposta sem HTTPError: sinaliza nova tentativa."""


# Consulta à API: 1 tentativa + até 2 novas tentativas para 5xx e falha de rede.
TENTATIVAS = 3
ESPERA_SEGUNDOS = 1.0

_LINK_PROXIMA = re.compile(r'<(?P<url>[^>]*)>;\s*rel=?"?next"?')


def _proxima_pagina(link: str | None) -> str | None:
    """A URL do `rel="next"` no cabeçalho `Link` da resposta, ou None."""
    if not link:
        return None
    for parte in link.split(","):
        m = _LINK_PROXIMA.search(parte.strip())
        if m:
            return m.group("url")
    return None


def fetch_releases(repo: str, token: str | None = None) -> list[dict]:
    """Todas as releases do repositório, seguindo a paginação da API.

    Pede 100 por página (`per_page=100`) e segue o cabeçalho `Link`
    (`rel="next"`) até a última.

    Raises:
        ErroRepositorioAusente: HTTP 404 — quem chama decide (o gerador avisa
            e pula o pacote).
        ErroConsultaReleases: HTTP 5xx ou falha de rede depois de 3 tentativas
            (com espera curta entre elas), HTTP 401/403 (credencial recusada)
            ou JSON inválido/inesperado — o índice não se monta com dados
            incompletos. O token nunca entra na mensagem.
    """
    url = f"https://api.github.com/repos/{ORG_NAME}/{repo}/releases?per_page=100"
    headers = {"User-Agent": "quantilica-index-builder"}
    if token:
        headers["Authorization"] = f"token {token}"

    releases: list[dict] = []
    visitadas: set[str] = set()
    while url and url not in visitadas:
        visitadas.add(url)
        status, corpo, proxima = _pagina_da_api(repo, url, headers)
        if status != 200:
            raise ErroConsultaReleases(f"{repo}: HTTP {status} em {url}")
        try:
            pagina = json.loads(corpo.decode("utf-8"))
        except ValueError as exc:
            raise ErroConsultaReleases(f"{repo}: JSON inválido em {url}") from exc
        if not isinstance(pagina, list):
            raise ErroConsultaReleases(f"{repo}: resposta inesperada da API em {url}")
        releases.extend(pagina)
        url = proxima
    return releases


def _pagina_da_api(
    repo: str, url: str, headers: dict[str, str]
) -> tuple[int, bytes, str | None]:
    """Uma página da API: `(status, corpo, próxima URL do Link)`.

    5xx (do HTTPError e do próprio status) e falha de rede ganham até 2 novas
    tentativas com espera curta. 404 vira `ErroRepositorioAusente` e 401/403
    abortam na primeira tentativa. A mensagem nunca traz o token: só o que a
    URL e o repositório já dizem.
    """
    ultimo: Exception | None = None
    for tentativa in range(TENTATIVAS):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as resp:
                status = resp.status
                if status >= 500:
                    # Cai no fluxo de nova tentativa (o urlopen normalmente já
                    # levanta HTTPError para 5xx; servidores intermediários
                    # podem devolver o status sem levantar).
                    raise _Falha5xx(f"{status}")
                return status, resp.read(), _proxima_pagina(resp.headers.get("Link"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise ErroRepositorioAusente(f"{repo}: HTTP 404 em {url}") from exc
            if exc.code in (401, 403):
                raise ErroConsultaReleases(
                    f"{repo}: HTTP {exc.code} em {url} — credencial recusada "
                    "(confira o GITHUB_TOKEN; o valor dele não vai no log)"
                ) from exc
            ultimo = exc
        except _Falha5xx as exc:
            ultimo = exc
        except OSError as exc:  # URLError, timeout de socket, DNS...
            ultimo = exc
        if tentativa + 1 < TENTATIVAS:
            time.sleep(ESPERA_SEGUNDOS)
    raise ErroConsultaReleases(
        f"{repo}: falha ao consultar {url} após {TENTATIVAS} tentativas: {ultimo}"
    ) from ultimo


def baixa_metadata(url: str) -> bytes:
    """Baixa o `<arquivo>.metadata` da release (PEP 658), com novas tentativas.

    5xx e falha de rede ganham até 2 novas tentativas com espera curta, como a
    consulta à API. O asset ausente da release não chega aqui: quem chama
    confere o irmão antes.

    Raises:
        ErroLeituraMetadata: HTTP 4xx/5xx ou falha de rede depois de 3
            tentativas.
    """
    headers = {"User-Agent": "quantilica-index-builder"}
    ultimo: Exception | None = None
    for tentativa in range(TENTATIVAS):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as resp:
                status = resp.status
                if status >= 500:
                    raise _Falha5xx(f"{status}")
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise ErroLeituraMetadata(
                    f"metadata ausente em {url} (HTTP 404)"
                ) from exc
            ultimo = exc
        except _Falha5xx as exc:
            ultimo = exc
        except OSError as exc:  # URLError, timeout de socket, DNS...
            ultimo = exc
        if tentativa + 1 < TENTATIVAS:
            time.sleep(ESPERA_SEGUNDOS)
    raise ErroLeituraMetadata(
        f"falha ao baixar {url} após {TENTATIVAS} tentativas: {ultimo}"
    ) from ultimo


def fragmento_sha256(digest: str | None) -> str:
    """O fragmento `#sha256=<hex>` do link PEP 503, ou vazio se não houver.

    A API das releases traz o campo `digest` como `<algoritmo>:<hex>` (hoje só
    `sha256`). Outro algoritmo, prefixo ausente ou hex que não tenha 64 dígitos
    não vira fragmento: pip compara o fragmento com o arquivo baixado, e um
    valor errado quebraria toda a instalação.
    """
    valor = (digest or "").strip()
    if valor.lower().startswith("sha256:"):
        valor = valor[len("sha256:") :]
    if re.fullmatch(r"[0-9a-fA-F]{64}", valor):
        return f"#sha256={valor.lower()}"
    return ""


def _metadata_irmao(wheel: dict, assets: dict[str, dict]) -> dict | None:
    """O asset `<wheel>.metadata` no endereço exato do PEP 658, ou None.

    O GitHub pode trocar caracteres do nome do arquivo; nesse caso o atributo
    mentiria (o instalador pediria um arquivo que não existe).
    """
    nome = wheel.get("name", "")
    if not nome.endswith(".whl"):
        return None
    irmao = assets.get(nome + ".metadata")
    url = wheel.get("browser_download_url", "")
    if not irmao or not url or irmao.get("browser_download_url") != url + ".metadata":
        return None
    return irmao


def valor_core_metadata(wheel: dict, assets: dict[str, dict]) -> str | None:
    """Valor do `data-core-metadata` do wheel, ou None se a release não o serve.

    O PEP 658 exige o `METADATA` em `<url do wheel>.metadata`. Só vale quando a
    release traz o asset `<wheel>.metadata` e o endereço dele é exatamente o do
    wheel mais `.metadata`. Com o `digest` do asset, o valor é `sha256=<hex>`;
    sem ele, `true` (o PEP 658 aceita quando o hash não existe).
    """
    irmao = _metadata_irmao(wheel, assets)
    if irmao is None:
        return None
    sha = fragmento_sha256(irmao.get("digest"))
    return sha[1:] if sha else "true"  # "#sha256=<hex>" -> "sha256=<hex>"


def requires_python_do_metadata(dados: bytes) -> str | None:
    """O `Requires-Python` do `METADATA` (Core Metadata), ou None.

    Só os cabeçalhos são lidos (até a primeira linha em branco): o corpo do
    METADATA, a descrição, pode repetir o nome do campo.
    """
    cabecalhos = BytesHeaderParser().parsebytes(dados)
    valor = cabecalhos.get("Requires-Python")
    return valor.strip() if valor and valor.strip() else None


def requires_python_da_release(
    assets: dict[str, dict], cache: dict[str, str | None] | None = None
) -> str | None:
    """O `Requires-Python` do METADATA publicado na release, ou None.

    O PEP 658 publica o `.metadata` do wheel; o sdist da mesma release usa o
    mesmo valor (é a mesma versão). Release sem o asset, ou cujo METADATA não
    traz o campo, fica sem o atributo. O `cache` evita baixar o mesmo arquivo
    duas vezes quando dois nomes servem as mesmas releases.
    """
    cache = {} if cache is None else cache
    for asset in assets.values():
        irmao = _metadata_irmao(asset, assets)
        if irmao is None:
            continue
        url = irmao.get("browser_download_url", "")
        if url not in cache:
            cache[url] = requires_python_do_metadata(baixa_metadata(url))
        if cache[url]:
            return cache[url]
    return None


def generate_index(registro: Registro | None = None) -> None:
    token = os.environ.get("GITHUB_TOKEN")
    registro = registro or carrega_registro()
    repos_do_pacote = registro.repos_do_pacote
    prefixos = registro.prefixo_de_arquivo
    requires_python = registro.requires_python_por_distribuicao
    cache_metadata: dict[str, str | None] = {}
    SIMPLE_DIR.mkdir(parents=True, exist_ok=True)

    sources_map: dict[str, str] = {}
    packages_found: list[str] = []

    for repo in registro.pacotes:
        pkg_name = repo.lower()
        releases: list[dict] = []
        ausentes: list[str] = []
        for candidato in repos_do_pacote.get(pkg_name, [repo]):
            try:
                releases = fetch_releases(candidato, token)
            except ErroRepositorioAusente:
                ausentes.append(candidato)
                continue
            if releases:
                break
        if not releases:
            if ausentes:
                repos_txt = ", ".join(f"{ORG_NAME}/{c}" for c in ausentes)
                print(
                    f"::warning::{pkg_name}: repositório sem releases para nós "
                    f"(HTTP 404: {repos_txt}); pacote pulado."
                )
            continue

        links: list[str] = []
        reqpy_declarado = requires_python.get(pkg_name)
        for pos, release in enumerate(releases):
            assets_por_nome = {a.get("name", ""): a for a in release.get("assets", [])}
            # O `requires_python` vale para os metadados da versão vigente: só
            # os arquivos da release mais recente (a API devolve as releases da
            # mais nova para a mais antiga) levam o atributo; as releases
            # antigas ficam como sempre foram instaláveis. Sem declaração no
            # registro, o valor sai do `Requires-Python` do METADATA publicado
            # na release (PEP 658), resolvido no primeiro arquivo do pacote.
            reqpy = reqpy_declarado
            for asset in release.get("assets", []):
                name = asset.get("name", "")
                download_url = asset.get("browser_download_url", "")

                is_pkg = (
                    name.endswith(".whl")
                    or name.endswith(".tar.gz")
                    or name.endswith(".zip")
                )
                if is_pkg and asset_do_pacote(pkg_name, name, prefixos):
                    if pos == 0 and reqpy is None:
                        reqpy = requires_python_da_release(
                            assets_por_nome, cache_metadata
                        )
                    sha = fragmento_sha256(asset.get("digest"))
                    attr = (
                        f' data-requires-python="{html.escape(reqpy)}"'
                        if reqpy and pos == 0
                        else ""
                    )
                    core = valor_core_metadata(asset, assets_por_nome)
                    if core:
                        # PEP 714 (`data-core-metadata`) e o nome legado do
                        # PEP 658, para os instaladores que ainda leem só ele.
                        attr += (
                            f' data-core-metadata="{core}"'
                            f' data-dist-info-metadata="{core}"'
                        )
                    links.append(
                        f'    <a href="{download_url}{sha}"{attr}>{name}</a><br/>'
                    )

        # Pacote renomeado sem nenhum arquivo (ainda sem release com o nome
        # novo) não entra no índice: o cli trata o que o índice lista como
        # instalável.
        if pkg_name in prefixos and not links:
            continue

        packages_found.append(pkg_name)

        short_name = pkg_name.replace("-fetcher", "")
        sources_map[short_name] = repo

        pkg_dir = SIMPLE_DIR / pkg_name
        pkg_dir.mkdir(parents=True, exist_ok=True)

        html_content = f"""<!DOCTYPE html>
<html>
  <head>
    <title>Links for {pkg_name}</title>
  </head>
  <body>
    <h1>Links for {pkg_name}</h1>
{"\n".join(links)}
  </body>
</html>
"""
        (pkg_dir / "index.html").write_text(html_content, encoding="utf-8")

    for apelido, repo in registro.apelidos_de_fonte.items():
        if repo in packages_found:
            sources_map[apelido] = repo

    root_links = [
        f'    <a href="{pkg}/">{pkg}</a><br/>' for pkg in sorted(packages_found)
    ]
    root_html = f"""<!DOCTYPE html>
<html>
  <head>
    <title>Simple Index</title>
  </head>
  <body>
    <h1>Simple Index</h1>
{"\n".join(root_links)}
  </body>
</html>
"""
    (SIMPLE_DIR / "index.html").write_text(root_html, encoding="utf-8")

    (PUBLIC_DIR / "sources.json").write_text(
        json.dumps(sources_map, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"Índice gerado com sucesso para {len(packages_found)} pacotes.")


if __name__ == "__main__":
    try:
        generate_index()
    except (ErroConsultaReleases, ErroRegistroInvalido) as exc:
        print(f"::error::build abortado: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
