#!/usr/bin/env python3
"""Publica o `<wheel>.metadata` (PEP 658) das releases que ainda não o têm.

As releases novas já saem com o asset (o workflow de release o grava). Para as
antigas, este script baixa cada wheel sem o asset irmão, confere o `digest` que a
API informa, extrai o `METADATA` e o anexa à release com `gh release upload`.

Sem `--aplicar` só lista o que faria (dry-run). Com `--aplicar` exige o `gh`
autenticado com escrita nos repositórios (execução manual, de quem é dono da
organização; o índice, que só lê, nunca roda isto).

    python scripts/backfill_metadata.py                       # lista
    python scripts/backfill_metadata.py --pacote anac-fetcher --aplicar
"""

from __future__ import annotations

import argparse
import hashlib
import os
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

import core_metadata
import gen_pip_index as gen


def pendentes(releases: list[dict]) -> list[tuple[str, dict]]:
    """(tag, asset do wheel) de cada wheel que não tem o `<wheel>.metadata` irmão."""
    out = []
    for release in releases:
        nomes = {a.get("name", "") for a in release.get("assets", [])}
        for asset in release.get("assets", []):
            nome = asset.get("name", "")
            if nome.endswith(".whl") and nome + ".metadata" not in nomes:
                out.append((release.get("tag_name", ""), asset))
    return out


def baixa(url: str, destino: Path, esperado: str | None) -> None:
    """Baixa o wheel e confere o sha256 que a API informou (se informou)."""
    req = urllib.request.Request(
        url, headers={"User-Agent": "quantilica-index-backfill"}
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        dados = resp.read()
    if esperado:
        obtido = hashlib.sha256(dados).hexdigest()
        if obtido != esperado.removeprefix("sha256:").lower():
            raise ValueError(f"sha256 de {url} não bate com o digest da release")
    destino.write_bytes(dados)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--pacote", action="append", help="só este pacote (repetível)")
    ap.add_argument("--aplicar", action="store_true", help="baixa, extrai e anexa")
    args = ap.parse_args(argv)

    token = os.environ.get("GITHUB_TOKEN")
    registro = gen.carrega_registro()
    repos_do_pacote = registro.repos_do_pacote
    prefixos = registro.prefixo_de_arquivo
    total = erros = 0
    for pkg in registro.pacotes:
        if args.pacote and pkg not in args.pacote:
            continue
        for repo in repos_do_pacote.get(pkg, [pkg]):
            try:
                releases = gen.fetch_releases(repo, token)
            except gen.ErroConsultaReleases as exc:
                print(f"::warning::{exc}", file=sys.stderr)
                continue
            if not releases:
                continue
            for tag, asset in pendentes(releases):
                nome = asset["name"]
                if not gen.asset_do_pacote(pkg, nome, prefixos):
                    continue
                total += 1
                print(f"{repo} {tag}: {nome}.metadata", end="")
                if not args.aplicar:
                    print("  (dry-run)")
                    continue
                with tempfile.TemporaryDirectory() as tmp:
                    wheel = Path(tmp) / nome
                    try:
                        baixa(asset["browser_download_url"], wheel, asset.get("digest"))
                        meta, valor = core_metadata.grava_metadata(wheel)
                        subprocess.run(
                            ["gh", "release", "upload", tag, str(meta),
                             "--repo", f"{gen.ORG_NAME}/{repo}"],
                            check=True,
                        )  # fmt: skip
                    except (
                        OSError,
                        ValueError,
                        core_metadata.ErroWheelSemMetadata,
                        subprocess.CalledProcessError,
                    ) as exc:
                        erros += 1
                        print(f"  ERRO: {exc}")
                        continue
                print(f"  ok {valor}")
            break  # o primeiro repositório com releases é o do pacote (como no índice)
    print(f"{total} wheel(s) sem metadata; {erros} erro(s).")
    return 1 if erros else 0


if __name__ == "__main__":
    raise SystemExit(main())
