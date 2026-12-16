"""O cache da fonte oficial só serve **registro definitivo** (correção da SPEC 012).

Defeito que o humano relatou usando a feature: o botão de sincronização não promovia nada. A
causa era este cache -- ``get_or_fetch`` dava **hit incondicional** em qualquer arquivo presente,
sem TTL e sem olhar o estado do evento. Os arquivos dos eventos-alvo foram materializados em
2026-09-01, pela varredura da SPEC 008, quando esses eventos **ainda não tinham acontecido**:
carregam ``Status: 'Upcoming'`` e ``Result.Method: null`` em **todas** as lutas.

Medido nos 1.347 payloads de ``.cache/ufc_official/`` em 2026-10-15:

====================================== =======
Status do evento                       Eventos
====================================== =======
``Final``                                1.212
``Over``                                   103
``Upcoming``                                18
``Canceled``                                14
====================================== =======

e, cruzando com a completude do card (toda luta com ``Method``): ``Final`` completo 1.185,
``Over`` completo 103, ``Final`` incompleto 27, ``Upcoming`` completo **0**, ``Canceled``
completo **0**. Os 18 ``Upcoming`` são **exatamente** os eventos que o botão existe para
sincronizar -- cobertura de 100% do defeito sobre o alvo da feature, e a razão de nenhum teste
tê-lo pegado: a suíte toda exercitava payload ``Final``.

É a mesma classe do cache ``bout_features`` que o ``CLAUDE.md`` registra em "Ordem de trabalho":
**serve verdade velha calando**.

Os testes usam capturas verbatim de ``fixtures/ufc_official/`` -- ``event_live_1124.json``
(``Final``) e ``event_live_1335.json`` (``Upcoming``, 13 de 13 lutas sem desfecho).
"""

from __future__ import annotations

import json
import logging
import shutil
from copy import deepcopy
from pathlib import Path

import pytest

from ingestion.ufc_official.cache import OfficialEventCache
from ingestion.ufc_official.dto import is_durable_event_payload

_FIXTURES = Path(__file__).parent / "fixtures" / "ufc_official"

_FINAL_EVENT_ID = 1124
_UPCOMING_EVENT_ID = 1335


def _raw(event_id: int) -> dict[str, object]:
    """Lê uma captura verbatim, exatamente como o CDN a devolveu."""
    conteudo = (_FIXTURES / f"event_live_{event_id}.json").read_text(encoding="utf-8")
    return json.loads(conteudo)  # type: ignore[no-any-return]


def _detail(payload: dict[str, object]) -> dict[str, object]:
    """Navegação tipada no envelope cru -- mantém o teste fora de ``Any``."""
    detail = payload["LiveEventDetail"]
    assert isinstance(detail, dict)
    return detail


def _com_status(event_id: int, status: str) -> dict[str, object]:
    """A captura crua com o ``Status`` trocado por outro que a fonte **comprovadamente** publica.

    Mutação de captura real (``deepcopy`` + troca de valor medido), o padrão já estabelecido por
    ``_com_tipo_trocado`` em ``test_ufc_official_contract_real_payload.py``. Inventar o payload
    inteiro é o que escondeu a divergência ``sigStrikes`` do M5 por meses.
    """
    payload = deepcopy(_raw(event_id))
    _detail(payload)["Status"] = status
    return payload


class _Fonte:
    """Buscador que **conta** chamadas e serve o corpo combinado.

    Espião no nível do ``fetch``, não do HTTP: é ele que distingue "servido do disco" de "foi
    buscado", que é precisamente a confusão que criou o defeito.
    """

    def __init__(self, payload: object) -> None:
        self._payload = payload
        self.chamadas = 0

    def __call__(self, event_id: int) -> object | None:
        self.chamadas += 1
        return self._payload


def _em_disco(cache_dir: Path, event_id: int) -> dict[str, object]:
    """O payload gravado em disco, relido do arquivo."""
    conteudo = (cache_dir / f"event_live_{event_id}.json").read_text(encoding="utf-8")
    return json.loads(conteudo)  # type: ignore[no-any-return]


# --------------------------------------------------------------------------- #
# O predicado de durabilidade -- forma de payload, logo mora no DTO
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("status", ["Final", "Over", "Canceled"])
def test_status_terminal_e_registro_duravel(status: str) -> None:
    """``Final``, ``Over`` e ``Canceled`` são terminais: o payload não muda mais no que importa.

    ``Canceled`` entra **por medição**: os 14 eventos cancelados do cache têm **zero** lutas no
    card, e um evento cancelado nunca ganha resultado nem luta. Tratá-lo como não-durável o
    re-sondaria para sempre sem nada a ganhar, e alargaria os buracos que a fronteira da
    descoberta tem de atravessar.
    """
    assert is_durable_event_payload(_com_status(_FINAL_EVENT_ID, status))


def test_evento_upcoming_nao_e_registro_duravel() -> None:
    """``Upcoming`` não é registro durável: o card ainda enche e o resultado ainda não saiu.

    É a extensão da tese que o cache já aplicava à ausência ("gravar a ausência congelaria o
    buraco"): só registro definitivo vai para o disco.
    """
    assert not is_durable_event_payload(_raw(_UPCOMING_EVENT_ID))


def test_final_com_card_incompleto_continua_duravel() -> None:
    """``Final`` com luta sem ``Method`` (27 casos medidos) **é** durável -- o porteiro é o evento.

    Card incompleto em evento realizado é luta cancelada dentro de card que aconteceu, não
    payload provisório. Fazer da completude do card o critério poria 27 eventos em re-busca
    eterna sem ganho: ``translate_outcome`` já devolve ``None`` para luta sem ``Method``, e a
    luta permanece ``scheduled`` -- estado contado e logado, nunca silencioso.
    """
    payload = deepcopy(_raw(_FINAL_EVENT_ID))
    card = _detail(payload)["FightCard"]
    assert isinstance(card, list)
    primeira = card[0]
    assert isinstance(primeira, dict)
    resultado = primeira["Result"]
    assert isinstance(resultado, dict)
    resultado["Method"] = None

    assert is_durable_event_payload(payload)


def test_status_desconhecido_nao_e_duravel(caplog: pytest.LogCaptureFixture) -> None:
    """Rótulo de estado fora do vocabulário medido não vai para o disco, e **avisa**.

    Aqui o desconhecido não levanta, de propósito: o predicado roda dentro de uma varredura de
    mais de mil ids, e abortar por um rótulo novo pararia a descoberta inteira. O lado seguro do
    desconhecido é "não congele isto em disco" -- quando não dá para decidir, vire guarda --, e o
    aviso nomeia o rótulo para que ele deixe de ser desconhecido na próxima execução.
    """
    with caplog.at_level(logging.WARNING, logger="ingestion.ufc_official.dto"):
        assert not is_durable_event_payload(_com_status(_FINAL_EVENT_ID, "Postponed"))

    assert "Postponed" in caplog.text


def test_payload_sem_forma_de_evento_nao_e_duravel() -> None:
    """Envelope vazio e corpo fora de forma não são duráveis -- nunca gravados."""
    assert not is_durable_event_payload({"LiveEventDetail": {}})
    assert not is_durable_event_payload("isto não é um evento")


# --------------------------------------------------------------------------- #
# A leitura: não-durável em disco NÃO é hit
# --------------------------------------------------------------------------- #


def test_payload_duravel_em_disco_e_servido_sem_buscar(tmp_path: Path) -> None:
    """O caminho barato continua barato: ``Final`` em disco custa **zero** busca."""
    shutil.copy(_FIXTURES / f"event_live_{_FINAL_EVENT_ID}.json", tmp_path)
    fonte = _Fonte(_raw(_FINAL_EVENT_ID))

    payload, cache_hit = OfficialEventCache(tmp_path).get_or_fetch(
        _FINAL_EVENT_ID, fonte, is_durable=is_durable_event_payload
    )

    assert cache_hit
    assert fonte.chamadas == 0
    assert payload == _raw(_FINAL_EVENT_ID)


def test_payload_upcoming_em_disco_nao_e_hit_e_dispara_rebusca(tmp_path: Path) -> None:
    """O conserto do defeito relatado: ``Upcoming`` em disco **não** é servido como hit.

    Antes, ``get_or_fetch`` devolvia o arquivo de 2026-09-01 e o evento jamais era promovido --
    a autoridade (grátis) nunca promovia nada e **tudo** caía no fallback da Cito, que é o
    caminho com quota: o inverso exato da precedência que a ADR 0008 decidiu.
    """
    shutil.copy(_FIXTURES / f"event_live_{_UPCOMING_EVENT_ID}.json", tmp_path)
    realizado = _com_status(_UPCOMING_EVENT_ID, "Final")
    fonte = _Fonte(realizado)

    payload, cache_hit = OfficialEventCache(tmp_path).get_or_fetch(
        _UPCOMING_EVENT_ID, fonte, is_durable=is_durable_event_payload
    )

    assert fonte.chamadas == 1
    assert not cache_hit
    assert payload == realizado


# --------------------------------------------------------------------------- #
# A escrita: o durável SOBRESCREVE o velho; o não-durável não é gravado
# --------------------------------------------------------------------------- #


def test_rebusca_duravel_sobrescreve_o_arquivo_velho(tmp_path: Path) -> None:
    """O arquivo ``Upcoming`` de 2026-09-01 é **substituído** pelo ``Final`` que a fonte publicou.

    ``get_or_fetch`` só gravava no miss; sem a sobrescrita, o próximo clique releria o retrato
    velho e o conserto da leitura se desfaria a cada execução.
    """
    shutil.copy(_FIXTURES / f"event_live_{_UPCOMING_EVENT_ID}.json", tmp_path)
    realizado = _com_status(_UPCOMING_EVENT_ID, "Final")
    cache = OfficialEventCache(tmp_path)

    cache.get_or_fetch(_UPCOMING_EVENT_ID, _Fonte(realizado), is_durable=is_durable_event_payload)

    assert _em_disco(tmp_path, _UPCOMING_EVENT_ID) == realizado
    # E o segundo passe volta a ser hit barato: o registro agora é definitivo.
    fonte = _Fonte(realizado)
    _payload, cache_hit = cache.get_or_fetch(
        _UPCOMING_EVENT_ID, fonte, is_durable=is_durable_event_payload
    )
    assert cache_hit
    assert fonte.chamadas == 0


def test_payload_upcoming_buscado_sobrescreve_o_retrato_velho_em_disco(tmp_path: Path) -> None:
    """O provisório buscado **vai** para o disco, sobrescrevendo o retrato anterior.

    Antes ele não era gravado, e o disco guardava para sempre o primeiro retrato do evento: o
    UFC 335 (1349) seguia com o card de 6 lutas de 2026-10-15 às vésperas do evento, e era esse
    arquivo que voltava no modo offline ou quando a origem falhava. Gravar não congela nada
    porque a durabilidade continua decidindo o **hit**: o provisório em disco nunca substitui uma
    busca (``test_payload_upcoming_em_disco_nao_e_hit_e_dispara_rebusca``). O que muda é que o
    fallback passa a ser a **última** leitura, não a primeira.
    """
    cache = OfficialEventCache(tmp_path)
    arquivo = tmp_path / f"event_live_{_UPCOMING_EVENT_ID}.json"
    retrato_velho = _raw(_UPCOMING_EVENT_ID)
    detalhe = retrato_velho["LiveEventDetail"]
    assert isinstance(detalhe, dict)
    detalhe["FightCard"] = detalhe["FightCard"][:1]
    tmp_path.mkdir(parents=True, exist_ok=True)
    arquivo.write_text(json.dumps(retrato_velho), encoding="utf-8")

    payload, cache_hit = cache.get_or_fetch(
        _UPCOMING_EVENT_ID,
        _Fonte(_raw(_UPCOMING_EVENT_ID)),
        is_durable=is_durable_event_payload,
    )

    assert payload == _raw(_UPCOMING_EVENT_ID)
    assert not cache_hit
    assert json.loads(arquivo.read_text(encoding="utf-8")) == _raw(_UPCOMING_EVENT_ID)


def test_ausencia_na_fonte_continua_sem_ir_para_o_disco(tmp_path: Path) -> None:
    """Regressão da regra que já valia: ``None`` do buscador não grava nada."""
    cache = OfficialEventCache(tmp_path)

    payload, cache_hit = cache.get_or_fetch(
        _FINAL_EVENT_ID, _Fonte(None), is_durable=is_durable_event_payload
    )

    assert payload is None
    assert not cache_hit
    assert not (tmp_path / f"event_live_{_FINAL_EVENT_ID}.json").exists()


# --------------------------------------------------------------------------- #
# O modo offline e a fronteira da descoberta
# --------------------------------------------------------------------------- #


def test_sem_nada_a_buscar_o_nao_duravel_em_disco_ainda_e_servido(tmp_path: Path) -> None:
    """Modo offline (``client=None``): o disco **é** a fonte, então o provisório é servido.

    A durabilidade decide se o disco pode **substituir** uma busca, não se o conteúdo existe.
    Sem nada para buscar não há substituição a recusar -- e recusar aqui faria o evento
    desaparecer do catálogo na demonstração com ``--fixture-dir``, trocando um defeito de dado
    velho por um de dado sumido.
    """
    shutil.copy(_FIXTURES / f"event_live_{_UPCOMING_EVENT_ID}.json", tmp_path)
    fonte = _Fonte(None)

    payload, cache_hit = OfficialEventCache(tmp_path).get_or_fetch(
        _UPCOMING_EVENT_ID, fonte, is_durable=is_durable_event_payload
    )

    assert fonte.chamadas == 1
    assert cache_hit
    assert payload == _raw(_UPCOMING_EVENT_ID)


def test_known_ids_mede_exploracao_do_espaco_de_ids_nao_frescor(tmp_path: Path) -> None:
    """``known_ids`` continua respondendo "até onde o espaço de ids foi explorado".

    São perguntas **diferentes**, e conflatá-las é o que regrediria a fronteira: a durabilidade
    diz se o conteúdo serve como registro; ``known_ids`` ancora a varredura no maior id já visto.
    Filtrar aqui encurtaria a varredura -- medido no cache real: o maior id conhecido é 1349 e o
    maior **durável** é 1347, e com os não-duráveis fora do disco o maior run de ids ausentes em
    [1, 1349] sobe de 1 para **15**, ainda abaixo de ``FRONTIER_MISS_STREAK`` (25), com folga de
    10. Essa folga é a premissa falsificável: se ela se fechar, a varredura trunca.
    """
    shutil.copy(_FIXTURES / f"event_live_{_UPCOMING_EVENT_ID}.json", tmp_path)
    shutil.copy(_FIXTURES / f"event_live_{_FINAL_EVENT_ID}.json", tmp_path)

    assert OfficialEventCache(tmp_path).known_ids() == {_UPCOMING_EVENT_ID, _FINAL_EVENT_ID}
