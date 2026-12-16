"""Cache em disco do payload **cru** de um evento da fonte oficial, por ``eventId``.

É o que torna a descoberta incremental possível: a varredura completa do intervalo de ids
acontece **uma vez**, e as execuções seguintes leem do disco em vez de rebaixar ~1.300 eventos.

O que está gravado é o JSON **como veio**
-----------------------------------------
Um arquivo por id com **todas** as chaves que a fonte devolveu, na ordem em que vieram -- sem
reconstrução de forma e sem passar por DTO nenhum (o que a reserialização não preserva é
espaçamento, não conteúdo). A leitura passa pelo **mesmo** ``parse_event`` da rede, então uma
quebra de contrato aparece igual vindo do disco ou vindo do cabo, e um campo que a fonte manda e
o DTO ignora continua no arquivo, disponível para a próxima sondagem.

A alternativa é conhecida e custou caro: o ``EventStatsCache`` da Cito guardava a forma já
desserializada (reconstruída a partir do DTO validado) e, com isso, escondeu por meses um campo
que a API devolvia e o DTO não declarava. Um cache que só sabe devolver o que o DTO de hoje
entende não serve para descobrir que o DTO de hoje está errado.

Ausência não é cacheada -- e o provisório tampouco
---------------------------------------------------
Só sucessos vão para o disco. Um id que hoje não existe pode existir amanhã (a fonte responde
**200 com envelope vazio**, não 404, para id inexistente), e gravar a ausência congelaria o
buraco para sempre. Re-sondar buracos é irrelevante em custo: a fonte é gratuita, sem
autenticação e sem gate de quota.

A mesma tese, estendida: **só registro definitivo vai para o disco**. Um evento ``Upcoming`` não
é registro durável -- o card ainda enche e o resultado ainda não saiu --, então gravá-lo
congelaria o **retrato** do mesmo modo que gravar a ausência congelaria o buraco. Esta regra
nasceu de um defeito relatado pelo humano usando a feature: este cache foi construído na SPEC
008 para backfill histórico, onde imutabilidade vale, e a SPEC 012 o reusou para evento que
acabou de acontecer, onde não vale. Os arquivos dos eventos-alvo eram de 2026-09-01, de quando
eles **ainda não tinham acontecido**, e o hit incondicional os servia para sempre: a autoridade
nunca promovia nada e tudo caía no fallback da Cito, o caminho com quota -- o inverso exato da
precedência da ADR 0008.

O predicado é **injetado** (``is_durable``), nunca decidido aqui: este cache não conhece a forma
do payload, e essa ignorância é load-bearing (ver abaixo). Quem conhece a forma é
``dto.is_durable_event_payload``.

Por que um cache novo e não ``CatalogPageCache``
-------------------------------------------------
As semânticas de chave e de invalidação diferem -- id de evento contra recorte de página
(``limit``/``from``/``to``), horizonte de um evento futuro contra o de uma página -- e o corpo
compartilhado seriam ~15 linhas de leitura e escrita de JSON. Extrair um cache genérico agora
seria abstração sobre duas formas diferentes na segunda ocorrência; a extração espera a
terceira.

Para revarrer o catálogo inteiro, apague o diretório (``rm -rf .cache/ufc_official``). Não há
flag para isso de propósito: uma revarredura completa é decisão consciente, não default.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

# Um arquivo por evento, nomeado pelo id -- o mesmo nome das capturas versionadas, para que um
# diretório de fixtures possa ser lido como cache no modo offline.
_FILENAME = "event_live_{event_id}.json"
_FILENAME_PATTERN = re.compile(r"^event_live_(?P<event_id>\d+)\.json$")


class OfficialEventCache:
    """Cache get-or-fetch em disco do payload cru de um evento, por ``eventId``."""

    def __init__(self, cache_dir: Path) -> None:
        self._cache_dir = cache_dir

    def _path(self, event_id: int) -> Path:
        return self._cache_dir / _FILENAME.format(event_id=event_id)

    def known_ids(self) -> set[int]:
        """Ids já materializados em disco -- é deles que sai a fronteira da próxima execução.

        Arquivo com nome fora do padrão é ignorado (o diretório de fixtures também guarda um
        ``README.md`` e capturas do endpoint de luta).

        **Não** aplica o predicado de durabilidade, e isso é decisão ativa: são perguntas
        diferentes. Durabilidade responde "este conteúdo serve como registro?"; ``known_ids``
        responde "até onde o espaço de ids já foi explorado?", que é o que ancora a fronteira da
        varredura. Filtrar aqui misturaria frescor com exploração e **encurtaria** a varredura --
        medido no cache real em 2026-10-15: maior id conhecido 1349, maior id durável 1347.
        Mesmo no pior caso (nenhum não-durável em disco), o maior run de ids ausentes em
        [1, 1349] sobe de 1 para 15, abaixo de ``FRONTIER_MISS_STREAK`` (25), com folga de 10.
        Essa folga é a premissa falsificável; o alarme é o de sempre -- a contagem de eventos da
        janela sem ``ufc_event_id`` subindo entre execuções.
        """
        if not self._cache_dir.is_dir():
            return set()
        encontrados = (
            _FILENAME_PATTERN.match(caminho.name) for caminho in self._cache_dir.iterdir()
        )
        return {int(match.group("event_id")) for match in encontrados if match is not None}

    def get_or_fetch(
        self,
        event_id: int,
        fetch: Callable[[int], object | None],
        *,
        is_durable: Callable[[object], bool],
    ) -> tuple[object | None, bool]:
        """Devolve ``(payload_cru, cache_hit)``; ``None`` no payload significa **ausente**.

        Hit: lê o JSON do disco sem chamar ``fetch`` -- **desde que** o que está lá seja registro
        durável. Miss (ou disco não-durável): chama ``fetch`` e grava o resultado cru,
        sobrescrevendo o arquivo velho -- inclusive o provisório, que nunca vira hit mas passa a
        ser a última leitura disponível para o fallback. Ausência (``None``) não é gravada.

        ``is_durable`` é **injetado**, não decidido aqui: este cache guarda o JSON cru e não
        conhece a forma do payload (ver o docstring do módulo), e é
        ``dto.is_durable_event_payload`` quem conhece. Argumento obrigatório de propósito -- um
        default permissivo seria exatamente o hit incondicional que serviu retrato velho em
        silêncio, e tornar o parâmetro obrigatório faz o verificador de tipos provar que nenhum
        chamador ficou de fora.

        Quando ``fetch`` nada devolve, o que está em disco é servido mesmo não sendo durável
        (``cache_hit=True``). A durabilidade decide se o disco pode **substituir** uma busca, não
        se o conteúdo existe: no modo offline (``client=None``) não há busca a substituir, e
        recusar ali faria o evento desaparecer do catálogo -- trocaria o defeito do dado velho
        pelo do dado sumido.
        """
        path = self._path(event_id)
        em_disco = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
        if em_disco is not None and is_durable(em_disco):
            return em_disco, True

        payload = fetch(event_id)
        if payload is None:
            return em_disco, em_disco is not None
        # O provisório também vai para o disco, sobrescrevendo o retrato anterior: ele nunca é
        # servido no lugar de uma busca (o hit acima exige durável), só no fallback sem busca --
        # e aí a última leitura vale mais que a primeira. Antes de 2026-12-10 ele não era
        # gravado, e o UFC 335 seguiu com o card de 2026-10-15 até a véspera do evento.
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        logger.debug("Evento %d gravado no cache em %s", event_id, path)
        return payload, False
