#!/usr/bin/env python3
"""Extrai o Core Metadata (arquivo `METADATA`) de wheels, para o PEP 658.

O PEP 658 (renomeado `data-core-metadata` pelo PEP 714) manda servir o
`METADATA` de cada wheel ao lado dele, com `.metadata` acrescentado ao nome do
arquivo: o instalador lê só esse arquivo, pequeno, em vez de baixar o wheel para
resolver as dependências.

Uso: `python scripts/core_metadata.py dist/*.whl` grava `<wheel>.metadata` ao
lado de cada wheel e imprime `<arquivo>  sha256=<hex>`. Só a biblioteca padrão.
"""

from __future__ import annotations

import hashlib
import sys
import zipfile
from pathlib import Path


class ErroWheelSemMetadata(Exception):
    """O wheel não tem exatamente um `<nome>.dist-info/METADATA` na raiz."""


def extrai_metadata(wheel: Path) -> bytes:
    """Os bytes do `METADATA` do wheel, sem alteração (o hash vale para eles).

    Raises:
        ErroWheelSemMetadata: não é um zip, ou não há um (e só um) `METADATA`
            em `*.dist-info/` na raiz do wheel.
    """
    try:
        with zipfile.ZipFile(wheel) as z:
            candidatos = [
                n
                for n in z.namelist()
                if n.count("/") == 1 and n.endswith(".dist-info/METADATA")
            ]
            if len(candidatos) != 1:
                raise ErroWheelSemMetadata(
                    f"{Path(wheel).name}: esperava um .dist-info/METADATA na raiz, "
                    f"achei {len(candidatos)}"
                )
            return z.read(candidatos[0])
    except zipfile.BadZipFile as exc:
        raise ErroWheelSemMetadata(
            f"{Path(wheel).name}: não é um wheel ({exc})"
        ) from exc


def grava_metadata(wheel: Path) -> tuple[Path, str]:
    """Grava `<wheel>.metadata` ao lado do wheel; devolve (arquivo, `sha256=<hex>`)."""
    dados = extrai_metadata(wheel)
    destino = wheel.with_name(wheel.name + ".metadata")
    destino.write_bytes(dados)
    return destino, "sha256=" + hashlib.sha256(dados).hexdigest()


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    rc = 0
    for arg in argv:
        try:
            destino, valor = grava_metadata(Path(arg))
        except (ErroWheelSemMetadata, OSError) as exc:
            print(f"::error::{exc}", file=sys.stderr)
            rc = 1
            continue
        print(f"{destino}  {valor}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
