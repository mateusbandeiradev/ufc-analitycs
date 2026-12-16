"""Testes de API do ``POST /api/v1/events/{id}/sync`` (SPEC 012, Sprint 02).

Primeiro endpoint de **escrita** de events: expõe a promoção da Sprint 01 e o fallback da Cito,
declarando na resposta qual fonte foi usada e quanta quota custou.

O espião vive no nível do CARREGADOR, nunca do HTTP (DP-12)
-----------------------------------------------------------
Espião de HTTP **não discrimina** aqui: o caminho da fonte oficial lê um cache em disco, então
uma implementação que consultasse a fonte **antes** do gate de estado também faria zero
requisições num cache hit, e a asserção "zero chamadas" passaria com a produção quebrada. O que
a CA-06 e a CA-07 precisam provar é "não tentou resolver a fonte" -- e isso só é observável onde
o carregador é invocado. Por isso a dependência sobreposta é ``get_event_sync_sources``.

O payload é **sempre captura verbatim** de ``tests/ingestion/fixtures/`` (mutada por ``deepcopy``
quando o caso exige um valor que a fonte comprovadamente publica). Copiá-la para ``apps/``
criaria uma segunda verdade, e montar o DTO à mão o deixaria divergir da forma real da fonte --
os dois defeitos que a regra "payload é sempre captura verbatim" evita.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.bouts.enums import BoutMethod, BoutStatus
from apps.bouts.models import Bout, BoutFighter
from apps.events.api import get_event_sync_sources
from apps.events.models import Event
from apps.events.services import SOURCE_USED_DESCRIPTION, EventSyncSources
from apps.fighters.models import Fighter
from ingestion.cito.client import CitoError
from ingestion.cito.dto import CitoStatsEnvelope
from ingestion.cito.gap_sync import map_stats_to_event
from ingestion.cito.outcome_fallback import CITO_CALLS_PER_EVENT, CitoEventOutcomes
from ingestion.normalize import normalize_name
from ingestion.ufc_official.dto import (
    UfcOfficialContractError,
    UfcOfficialError,
    UfcOfficialEvent,
    parse_event,
)
from mma_analytics.app import create_app
from mma_analytics.db import get_session
from tests.ingestion.test_ufc_official_promotion import (
    _BLUE_WINNER_FIGHT_ID,
    _EVENT_ID,
    _FIGHTS_IN_CARD,
    _SOURCE,
    _UPCOMING_EVENT_ID,
    _dicionario,
    _fighter_id,
    _instantaneo,
    _lista,
    _luta_persistida,
    _oficial,
    _raw,
    _semeia_card,
)

# Rótulo que a fonte nunca publicou: os 11 rótulos reais foram medidos em 1.355 payloads.
_ROTULO_INVENTADO = "Golpe Mortal Inventado"
# O ``cito_slug`` dos eventos defasados reais vem do catálogo da Cito (M9, Slice 04).
CITO_SLUG = "ufc-282"


class _FonteEspia:
    """Dublê de ``EventSyncSources`` que CONTA consultas por fonte.

    Serve o que lhe foi dado e registra quantas vezes cada carregador foi invocado. É o
    contador que prova "não buscou" (CA-06) e "zero chamadas a qualquer fonte" (CA-07) -- uma
    afirmação sobre a **tentativa de resolver a fonte**, que nenhum espião de HTTP consegue
    fazer (ver a docstring do módulo).

    ``official``/``cito`` nulos significam "esta fonte não foi preparada para este caso": o
    carregador levanta se for chamado, então um caminho que a consulte indevidamente falha
    ruidosamente em vez de passar calado.
    """

    def __init__(
        self,
        official: UfcOfficialEvent | None = None,
        cito: CitoEventOutcomes | None = None,
        erro_oficial: Exception | None = None,
        erro_cito: Exception | None = None,
    ) -> None:
        self._official = official
        self._cito = cito
        self._erro_oficial = erro_oficial
        self._erro_cito = erro_cito
        self.consultas_oficial = 0
        self.consultas_cito = 0

    @property
    def consultas(self) -> int:
        """Consultas somadas das duas fontes -- é este zero que a CA-07 exige."""
        return self.consultas_oficial + self.consultas_cito

    def load_official(self, ufc_event_id: int) -> UfcOfficialEvent:
        self.consultas_oficial += 1
        if self._erro_oficial is not None:
            raise self._erro_oficial
        if self._official is None:
            raise AssertionError(
                f"a fonte oficial foi consultada ({ufc_event_id}) sem ter sido preparada"
            )
        return self._official

    def load_cito(self, cito_slug: str) -> CitoEventOutcomes:
        self.consultas_cito += 1
        if self._erro_cito is not None:
            raise self._erro_cito
        if self._cito is None:
            raise AssertionError(f"a Cito foi consultada ({cito_slug}) sem ter sido preparada")
        return self._cito

    @property
    def sources(self) -> EventSyncSources:
        """Os dois carregadores na forma que a dependência da API devolve."""
        return EventSyncSources(load_official=self.load_official, load_cito=self.load_cito)


@contextmanager
def _client(db_session: Session, fonte: _FonteEspia) -> Iterator[TestClient]:
    """``TestClient`` com ``get_session`` e ``get_event_sync_sources`` sobrepostos.

    A sessão aponta para a transação do teste (o ``commit`` do service acontece dentro dela e
    não encerra a transação externa); as fontes apontam para o espião. Context manager para que
    os ``dependency_overrides`` sejam limpos ao fim de cada caso, sem vazamento entre testes.
    """
    app = create_app()
    app.dependency_overrides[get_session] = lambda: db_session
    app.dependency_overrides[get_event_sync_sources] = lambda: fonte.sources
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.clear()


def _semeia_evento_agendado(
    db_session: Session, official: UfcOfficialEvent
) -> tuple[int, dict[int, int]]:
    """Semeia o evento com o card inteiro ``scheduled``; devolve ``(event_id, FightId -> bout_id)``.

    Reusa o semeador da Sprint 01 (``tests.ingestion.test_ufc_official_promotion``) em vez de
    reimplementá-lo: os nomes são os **reais** da captura (é por eles que o casamento acontece) e
    o canto persistido é o da própria fonte. Precedente de reuso entre módulos de teste:
    ``apps/predictions/tests/test_api.py`` importa de ``tests.analysis.test_predict``.

    O ``cito_slug`` é gravado aqui porque é ele que habilita o fallback -- os eventos defasados
    reais o têm (foi a Slice 04 do M9 que os pré-persistiu com o slug do catálogo da Cito). Sem
    ele o fallback é pulado com aviso, e esse caso tem teste próprio em ``test_services.py``.
    """
    bout_ids = _semeia_card(db_session, official)
    luta = db_session.get(Bout, bout_ids[_BLUE_WINNER_FIGHT_ID])
    assert luta is not None
    evento = db_session.get(Event, luta.event_id)
    assert evento is not None
    evento.cito_slug = CITO_SLUG
    db_session.flush()
    return luta.event_id, bout_ids


# --------------------------------------------------------------------------- #
# CA-01 / CA-03 -- o endpoint promove, grava os quatro campos e declara o custo
# --------------------------------------------------------------------------- #


def test_sync_promove_o_card_e_declara_fonte_e_custo(db_session: Session) -> None:
    """CA-01: 200 com o relatório, e as 12 lutas realmente ``completed`` no banco.

    O efeito é verificado **relendo o banco** depois da resposta: é isso que prova que o
    ``commit`` explícito do service aconteceu, em vez de a gravação se perder no teardown da
    sessão do request.

    ``quota_calls_spent`` é zero no caminho da oficial -- a fonte é gratuita e não tem teto.
    """
    official = _oficial()
    event_id, bout_ids = _semeia_evento_agendado(db_session, official)
    fonte = _FonteEspia(official=official)

    with _client(db_session, fonte) as client:
        resposta = client.post(f"/api/v1/events/{event_id}/sync")

    assert resposta.status_code == 200
    corpo = resposta.json()
    assert corpo == {
        "promoted": _FIGHTS_IN_CARD,
        "without_outcome": 0,
        "source_used": "ufc_official",
        "quota_calls_spent": 0,
    }
    for bout_id in bout_ids.values():
        luta = _luta_persistida(db_session, bout_id)
        assert luta.status is BoutStatus.COMPLETED
        assert luta.method is not None
        assert luta.round is not None
        assert luta.ending_time_seconds is not None
    assert fonte.consultas_oficial == 1
    assert fonte.consultas_cito == 0


def test_sync_grava_o_vencedor_do_canto_azul(db_session: Session) -> None:
    """CA-03: Du Plessis vence no canto **azul** e é ele que vai para ``winner_id``.

    Se o vencedor saísse do ``Corner``, o gravado seria Till. O caso é escolhido justamente
    porque o vencedor **não** é o vermelho -- é o vazamento que a ADR 0007 existe para impedir,
    agora reconfirmado pelo caminho HTTP.
    """
    official = _oficial()
    event_id, bout_ids = _semeia_evento_agendado(db_session, official)

    with _client(db_session, _FonteEspia(official=official)) as client:
        resposta = client.post(f"/api/v1/events/{event_id}/sync")

    assert resposta.status_code == 200
    luta = _luta_persistida(db_session, bout_ids[_BLUE_WINNER_FIGHT_ID])
    assert luta.method is BoutMethod.SUBMISSION
    assert luta.round == 3
    assert luta.ending_time_seconds == 163
    assert luta.winner_id == _fighter_id(db_session, "Dricus Du Plessis")
    assert luta.winner_id != _fighter_id(db_session, "Darren Till")


def test_sync_nao_altera_o_source_da_linha(db_session: Session) -> None:
    """CA-01: ``source`` é a origem da **linha**, não do campo -- continua ``"cito"``.

    Convenção do CLAUDE.md: um endpoint que preenche campos vindos de outra fonte **mantém** o
    ``source`` da linha, e nada de valor composto (``"kaggle+cito"``) -- o ``source`` é
    comparado por igualdade por consumidores reais.
    """
    official = _oficial()
    event_id, _ = _semeia_evento_agendado(db_session, official)

    with _client(db_session, _FonteEspia(official=official)) as client:
        assert client.post(f"/api/v1/events/{event_id}/sync").status_code == 200

    assert {luta.source for luta in db_session.scalars(select(Bout))} == {_SOURCE}


# --------------------------------------------------------------------------- #
# CA-07 -- evento sem ``ufc_event_id``: 409 sem gastar chamada nenhuma
# --------------------------------------------------------------------------- #


def test_sync_sem_ufc_event_id_responde_409_sem_consultar_fonte_nenhuma(
    db_session: Session,
) -> None:
    """CA-07: 409 ``missing_official_id`` e o espião prova **zero** consultas às duas fontes.

    A asserção que morde é ``fonte.consultas == 0``: se o service resolvesse o carregador antes
    de checar o identificador, o contador subiria para 1 e o teste quebraria. Verificado por
    mutação (remover o gate do identificador do service derruba este teste).

    É o 409 que a interface usa como protocolo para chamar o ``discover`` antes -- o ``sync``
    **não** o chama por dentro (D-03).
    """
    official = _oficial()
    event_id, _ = _semeia_evento_agendado(db_session, official)
    evento = db_session.get(Event, event_id)
    assert evento is not None
    evento.ufc_event_id = None
    db_session.flush()
    fonte = _FonteEspia(official=official)

    with _client(db_session, fonte) as client:
        resposta = client.post(f"/api/v1/events/{event_id}/sync")

    assert resposta.status_code == 409
    assert resposta.json()["detail"]["code"] == "missing_official_id"
    assert fonte.consultas == 0


def test_sync_de_evento_inexistente_responde_404(db_session: Session) -> None:
    """404, nunca 409: o 409 é exclusivamente sobre o identificador de um evento que existe."""
    fonte = _FonteEspia()

    with _client(db_session, fonte) as client:
        resposta = client.post("/api/v1/events/987654/sync")

    assert resposta.status_code == 404
    assert fonte.consultas == 0


# --------------------------------------------------------------------------- #
# CA-06 -- idempotência por estado, via HTTP
# --------------------------------------------------------------------------- #


def test_segundo_sync_nao_escreve_nada_e_nao_gasta_quota(db_session: Session) -> None:
    """CA-06 **ajustado** pela correção: o segundo ``POST`` não escreve e não gasta quota.

    O que mudou e por quê
    ---------------------
    A redação original do RF-04 era "não escreve **nem busca** nada", e o teste a fixava com
    ``fonte.consultas == 1``. Com a inserção das lutas que faltam, a **autoridade** passa a ser
    consultada em todo clique: a pergunta "o card persistido está completo?" só se responde
    comparando com o card dela, e não há como gatear a inserção em "existe luta agendada" --
    o evento 806 tem **zero** agendadas e sete lutas faltando, e é exatamente o caso que o
    humano relatou.

    O que o RF-04 protege de fato continua fixado aqui, e é o que as asserções mordem:

    - **zero escrita** no segundo clique (``_instantaneo`` idêntico);
    - **zero quota** (``consultas_cito == 0`` e ``quota_calls_spent == 0``) -- a Cito segue
      gateada por estado, e é dela que o free tier de 500 req/mês depende;
    - **uma** consulta à autoridade por clique, nunca duas (``consultas_oficial == 2`` em dois
      cliques): os dois passos compartilham o mesmo payload memoizado. É esta asserção que
      derruba um carregamento duplicado.

    A consulta à autoridade é gratuita, sem autenticação e servida do cache em disco quando o
    payload é durável -- e o conserto do cache é o que garante o "quando" (ver
    ``tests/ingestion/test_ufc_official_cache_durabilidade.py``).

    ``source_used`` segue ``"none"``: nenhuma fonte foi **acionada**, porque não havia luta
    agendada -- e isso não é o mesmo que "nenhuma requisição aconteceu", como o
    ``consultas_oficial == 2`` logo acima deixa claro. Definição única em
    ``services.SOURCE_USED_DESCRIPTION``; a concordância entre ela e o contrato publicado tem
    guarda em ``test_contrato_publica_a_definicao_unica_de_source_used``.
    """
    official = _oficial()
    event_id, _ = _semeia_evento_agendado(db_session, official)
    fonte = _FonteEspia(official=official)

    with _client(db_session, fonte) as client:
        primeira = client.post(f"/api/v1/events/{event_id}/sync")
        antes = _instantaneo(db_session, event_id)
        segunda = client.post(f"/api/v1/events/{event_id}/sync")

    assert primeira.status_code == 200
    assert primeira.json()["promoted"] == _FIGHTS_IN_CARD
    assert segunda.status_code == 200
    assert segunda.json() == {
        "promoted": 0,
        "without_outcome": 0,
        "source_used": "none",
        "quota_calls_spent": 0,
    }
    assert fonte.consultas_oficial == 2  # uma por clique, nunca duas no mesmo
    assert fonte.consultas_cito == 0
    assert _instantaneo(db_session, event_id) == antes


# --------------------------------------------------------------------------- #
# Definição de ``source_used`` -- o contrato publica a canônica, e o comportamento a confirma
# --------------------------------------------------------------------------- #


def test_contrato_publica_a_definicao_unica_de_source_used(db_session: Session) -> None:
    """A descrição servida do campo **é** ``SOURCE_USED_DESCRIPTION``, não uma paráfrase dela.

    Defeito que esta guarda fecha (ressalva nº 1 da 2ª rodada de revisão da SPEC 012): o campo
    tinha **duas** definições em prosa, e **nenhuma das duas** descrevia o comportamento.

    - *"a fonte de menor precedência **consultada**"* -- a que ia ao OpenAPI, e que a tela
      seguia. Falsa desde que ``insert_missing_bouts`` passou a comparar o card persistido com o
      da autoridade: ela é requisitada em **toda** execução, e o campo ainda sai ``"none"``. É o
      contraexemplo que este teste carrega no corpo.
    - *"a fonte que **forneceu dado gravado**"* -- a do docstring do service. Falsa na degradação
      da DP-07: a Cito falha, não grava nada, e o campo sai ``"cito"`` (fixado por
      ``test_falha_da_cito_degrada_para_200_preservando_o_trabalho_da_autoridade``).

    A cura é estrutural, não redacional: a definição existe **uma vez**, em
    ``apps.events.services.SOURCE_USED_DESCRIPTION``, e o contrato a **publica** -- o
    ``description`` do campo é aquele objeto, não um texto redigitado no schema. Era a redigitação
    que permitia a deriva, e é por isso que a asserção é de **igualdade com a constante**: um
    texto novo escrito só no schema deixa de casar.

    O contraexemplo mora aqui junto de propósito. Ele é o fato que derruba a definição antiga, e
    quem for reescrever a canônica encontra, no mesmo corpo de teste, o comportamento que a nova
    redação precisa descrever. A sobreposição com a CA-06 é deliberada: lá a asserção serve à
    idempotência, aqui ao significado do campo.
    """
    official = _oficial()
    event_id, bout_ids = _semeia_evento_agendado(db_session, official)
    for bout_id in bout_ids.values():  # card completo: nada a acionar, nada a inserir
        luta = db_session.get(Bout, bout_id)
        assert luta is not None
        luta.status = BoutStatus.COMPLETED
    db_session.flush()
    fonte = _FonteEspia(official=official)

    with _client(db_session, fonte) as client:
        contrato = client.get("/openapi.json").json()
        resposta = client.post(f"/api/v1/events/{event_id}/sync")

    publicada = contrato["components"]["schemas"]["EventSyncReportOut"]["properties"][
        "source_used"
    ]["description"]
    assert publicada == SOURCE_USED_DESCRIPTION
    # O contraexemplo: a autoridade FOI requisitada e, ainda assim, nenhuma fonte foi acionada.
    assert resposta.status_code == 200
    assert resposta.json()["source_used"] == "none"
    assert fonte.consultas_oficial == 1
    assert fonte.consultas_cito == 0
    assert resposta.json()["quota_calls_spent"] == 0


# --------------------------------------------------------------------------- #
# CA-P1 / CA-02 -- a escada de erro: subtipo antes do pai
# --------------------------------------------------------------------------- #


def _card_com_metodo_invalido_na_ultima_luta() -> UfcOfficialEvent:
    """A captura verbatim com o ``Method`` da **última** luta trocado por um rótulo inventado.

    A posição é **load-bearing**: na primeira luta do card, uma implementação de fase única
    também levantaria antes de escrever, e o teste passaria com a produção quebrada -- foi
    exatamente esse o defeito pego por mutação na Sprint 01. Na última, só o desenho de duas
    fases (traduzir tudo, depois escrever) impede a promoção parcial.
    """
    bruto = deepcopy(_raw(f"event_live_{_EVENT_ID}.json"))
    detalhe = _dicionario(bruto["LiveEventDetail"])
    ultima = _dicionario(_lista(detalhe["FightCard"])[-1])
    _dicionario(ultima["Result"])["Method"] = _ROTULO_INVENTADO
    return parse_event(bruto, event_id=_EVENT_ID)


def test_rotulo_de_metodo_inventado_responde_500_nomeando_a_luta_e_o_rotulo(
    db_session: Session,
) -> None:
    """CA-P1 / CA-02: 500 ``unmapped_outcome_label``, e **nenhuma** luta promovida.

    500 e não 502: 502 se lê como transitório, e repetir nunca conserta um rótulo que o nosso
    mapa não tem -- o operador reencaminharia e concluiria, errado, que a fonte está instável.

    A mensagem carrega o rótulo ofensor e o identificador da luta da fonte, prefixados pelo
    ``event_id``: o operador precisa saber **qual luta e qual rótulo**, nunca "deu erro".
    """
    event_id, bout_ids = _semeia_evento_agendado(db_session, _oficial())
    fonte = _FonteEspia(official=_card_com_metodo_invalido_na_ultima_luta())

    with _client(db_session, fonte) as client:
        resposta = client.post(f"/api/v1/events/{event_id}/sync")

    assert resposta.status_code == 500
    detalhe = resposta.json()["detail"]
    assert detalhe["code"] == "unmapped_outcome_label"
    assert _ROTULO_INVENTADO in detalhe["message"]
    assert str(event_id) in detalhe["message"]
    # Duas fases: nada foi escrito, nem nas lutas cujo desfecho traduziu sem problema.
    for bout_id in bout_ids.values():
        luta = _luta_persistida(db_session, bout_id)
        assert luta.status is BoutStatus.SCHEDULED
        assert luta.method is None


def test_quebra_de_contrato_da_fonte_responde_500_e_nao_502(db_session: Session) -> None:
    """CA-P1: ``UfcOfficialContractError`` -> 500 ``source_contract_changed``.

    Subtipo **antes** do pai no ``except``: com o pai na frente, o Python casaria o primeiro
    ramo compatível e este caso viria como 502 "indisponível" -- uma leitura que convida ao
    retry, e retry nenhum conserta contrato mudado.
    """
    event_id, _ = _semeia_evento_agendado(db_session, _oficial())
    fonte = _FonteEspia(erro_oficial=UfcOfficialContractError("FightCard ausente no envelope"))

    with _client(db_session, fonte) as client:
        resposta = client.post(f"/api/v1/events/{event_id}/sync")

    assert resposta.status_code == 500
    assert resposta.json()["detail"]["code"] == "source_contract_changed"


def test_fonte_oficial_inalcancavel_responde_502(db_session: Session) -> None:
    """CA-P1: ``UfcOfficialError`` -> 502 ``official_source_unavailable``.

    Aqui 502 é **verdade**: a fonte está fora do ar, e repetir pode resolver. É o ramo do pai da
    hierarquia, declarado **depois** dos dois subtipos.
    """
    event_id, _ = _semeia_evento_agendado(db_session, _oficial())
    fonte = _FonteEspia(erro_oficial=UfcOfficialError("A fonte oficial respondeu 503"))

    with _client(db_session, fonte) as client:
        resposta = client.post(f"/api/v1/events/{event_id}/sync")

    assert resposta.status_code == 502
    assert resposta.json()["detail"]["code"] == "official_source_unavailable"


# --------------------------------------------------------------------------- #
# CA-08 -- o fallback para a Cito, visto pelo endpoint
# --------------------------------------------------------------------------- #

# A última luta de UFC 282 na captura: é dela que o desfecho oficial é removido para que o
# fallback tenha exatamente uma luta a resolver.
_ULTIMA_FIGHT_ID = 10279
_ULTIMA_VERMELHO = "Cameron Saaiman"
_ULTIMA_AZUL = "Steven Koslow"


def _card_oficial_sem_desfecho_na_ultima_luta() -> UfcOfficialEvent:
    """A captura verbatim com o ``Result.Method`` da última luta **nulo**.

    ``Method`` nulo é a fonte dizendo "esta luta ainda não tem desfecho publicado" -- a forma
    real de 13 de 13 lutas de ``event_live_1335`` (UFC 331, ``Upcoming``). É ausência legítima,
    não degradação: é exatamente o estado que faz o fallback existir.
    """
    bruto = deepcopy(_raw(f"event_live_{_EVENT_ID}.json"))
    detalhe = _dicionario(bruto["LiveEventDetail"])
    ultima = _dicionario(_lista(detalhe["FightCard"])[-1])
    assert ultima["FightId"] == _ULTIMA_FIGHT_ID
    _dicionario(ultima["Result"])["Method"] = None
    return parse_event(bruto, event_id=_EVENT_ID)


def _bruto_da_cito_para_a_ultima_luta() -> dict[str, object]:
    """O card verbatim da Cito, com os cantos da última luta renomeados para os de UFC 282.

    A captura é a de um Fight Night real (13 lutas, forma verbatim); o que muda são **só os
    nomes de exibição** de um par de cantos -- um valor que a fonte comprovadamente publica.
    Não existe captura da Cito para UFC 282, e montar um ``CitoEvent`` inteiro à mão o deixaria
    divergir da forma real; mutar valor numa captura verbatim é o padrão que o projeto usa
    (``deepcopy`` + troca de valor), e preserva o caminho borda -> DTO -> domínio.

    O ``winnerFighterSlug`` da captura aponta para o segundo canto, que recebe o nome do
    vencedor real daquela luta -- então o vencedor continua saindo do slug, nunca do ``corner``.

    Devolvido **cru** para que o caso de conteúdo recusado possa mutar um campo a mais (o
    ``method``) antes do DTO: é só assim que a exceção vem da **produção**, no ponto real em que
    ela é levantada, em vez de ser injetada pelo dublê.
    """
    caminho = Path(__file__).resolve().parents[3] / "tests" / "ingestion" / "fixtures"
    bruto: dict[str, object] = json.loads(
        (caminho / "event_stats_ufc-fight-night-august-22-2026.json").read_text(encoding="utf-8")
    )
    ultima = _dicionario(_lista(_dicionario(bruto["data"])["bouts"])[-1])
    cantos = [_dicionario(item) for item in _lista(ultima["fighters"])]
    cantos[0]["fighterName"] = _ULTIMA_AZUL
    cantos[1]["fighterName"] = _ULTIMA_VERMELHO
    assert ultima["winnerFighterSlug"] == cantos[1]["fighterSlug"]
    return bruto


def _desfechos_da_cito(bruto: dict[str, object]) -> CitoEventOutcomes:
    """Leva o bruto pelo caminho real borda -> DTO -> domínio, como o carregador faz."""
    evento = map_stats_to_event(CitoStatsEnvelope.model_validate(bruto).data)
    return CitoEventOutcomes(event=evento, quota_calls_spent=CITO_CALLS_PER_EVENT)


def _desfechos_da_cito_para_a_ultima_luta() -> CitoEventOutcomes:
    """O card da Cito que resolve exatamente a luta que a autoridade deixou sem desfecho."""
    return _desfechos_da_cito(_bruto_da_cito_para_a_ultima_luta())


def _desfechos_da_cito_com_token_de_metodo_inventado() -> CitoEventOutcomes:
    """O mesmo card, com o ``method`` da última luta trocado por um token fora do mapa.

    É um dos **três** conteúdos que a Cito pode publicar e que o fallback recusa a traduzir
    (os outros dois: par de nomes duplicado no card e vencedor fora dos cantos persistidos).
    Os três levantam ``CitoOutcomeError`` na FASE 1 de ``promote_event_bouts_from_cito``, antes
    da única passagem de escrita -- por isso um caso basta para exercitar o ramo da rota.
    """
    bruto = _bruto_da_cito_para_a_ultima_luta()
    ultima = _dicionario(_lista(_dicionario(bruto["data"])["bouts"])[-1])
    ultima["method"] = _ROTULO_INVENTADO
    return _desfechos_da_cito(bruto)


def test_luta_sem_desfecho_na_oficial_cai_na_cito_e_declara_o_custo(db_session: Session) -> None:
    """CA-08: a luta que a autoridade não resolveu é promovida pela Cito, com custo declarado.

    ``promoted`` soma as duas fontes; ``source_used`` é ``"cito"`` -- a substituta de menor
    precedência foi **acionada**, que é o fato que importa para a ADR 0008 (ver
    ``services.SOURCE_USED_DESCRIPTION``) --, e ``quota_calls_spent`` declara o gasto ao lado,
    então nada de custo fica escondido.
    """
    event_id, bout_ids = _semeia_evento_agendado(db_session, _oficial())
    fonte = _FonteEspia(
        official=_card_oficial_sem_desfecho_na_ultima_luta(),
        cito=_desfechos_da_cito_para_a_ultima_luta(),
    )

    with _client(db_session, fonte) as client:
        resposta = client.post(f"/api/v1/events/{event_id}/sync")

    assert resposta.status_code == 200
    assert resposta.json() == {
        "promoted": _FIGHTS_IN_CARD,
        "without_outcome": 0,
        "source_used": "cito",
        "quota_calls_spent": CITO_CALLS_PER_EVENT,
    }
    assert fonte.consultas_oficial == 1
    assert fonte.consultas_cito == 1
    ultima = _luta_persistida(db_session, bout_ids[_ULTIMA_FIGHT_ID])
    assert ultima.status is BoutStatus.COMPLETED
    assert ultima.method is BoutMethod.KO_TKO
    assert ultima.ending_time_seconds == 102
    assert ultima.winner_id == _fighter_id(db_session, _ULTIMA_VERMELHO)


def test_falha_da_cito_degrada_para_200_preservando_o_trabalho_da_autoridade(
    db_session: Session, caplog: pytest.LogCaptureFixture
) -> None:
    """CA-08 / DP-07: ``CitoError`` no fallback **não** derruba a resposta.

    Três razões: (a) a fonte oficial é a autoridade e o trabalho correto dela não se joga fora
    por um soluço da substituta; (b) derrubar faria o retry gastar quota de novo, que é o que o
    gate existe para evitar; (c) subdeclarar custo é o defeito oposto -- ``quota_calls_spent``
    reporta o **teto**, nunca zero, porque ``CallBudget.charge`` cobra ANTES do fetch e, se o
    cliente foi alcançado, a chamada já estava paga.
    """
    event_id, bout_ids = _semeia_evento_agendado(db_session, _oficial())
    fonte = _FonteEspia(
        official=_card_oficial_sem_desfecho_na_ultima_luta(),
        erro_cito=CitoError("Cito respondeu 500"),
    )

    with (
        caplog.at_level(logging.WARNING, logger="apps.events.services"),
        _client(db_session, fonte) as client,
    ):
        resposta = client.post(f"/api/v1/events/{event_id}/sync")

    assert resposta.status_code == 200
    assert resposta.json() == {
        "promoted": _FIGHTS_IN_CARD - 1,
        "without_outcome": 1,
        "source_used": "cito",
        "quota_calls_spent": CITO_CALLS_PER_EVENT,
    }
    assert "Cito" in caplog.text
    # As promoções da autoridade estão **persistidas**: relendo o banco, só a última sobrou.
    ultima = _luta_persistida(db_session, bout_ids[_ULTIMA_FIGHT_ID])
    assert ultima.status is BoutStatus.SCHEDULED
    for fight_id, bout_id in bout_ids.items():
        if fight_id == _ULTIMA_FIGHT_ID:
            continue
        assert _luta_persistida(db_session, bout_id).status is BoutStatus.COMPLETED


def test_conteudo_recusado_da_cito_responde_500_com_codigo_legivel_por_maquina(
    db_session: Session,
) -> None:
    """R-06: ``CitoOutcomeError`` ganha ramo na escada -- 500 ``cito_outcome_rejected``.

    Sem o ramo a exceção subia até o handler default do FastAPI e o corpo saía
    ``{"detail": "Internal Server Error"}``, **sem** o ``{code, message}`` que a DP-03 fixou
    para todos os outros erros. A tela acertava a frase de qualquer jeito, porque decide pelo
    **status** -- acaso feliz, não contrato: era a única exceção nova sem teste de endpoint.

    500 e não 502, pela mesma razão do ``unmapped_outcome_label`` da autoridade: 502 se lê como
    transitório e convida ao retry, e retry nenhum traduz um token que o nosso mapa não tem --
    aqui ele ainda custaria quota de novo.

    **Um** código para os três conteúdos recusados (token fora do mapa, par de nomes duplicado,
    vencedor fora dos cantos) porque a ação humana é a mesma nos três: não reencaminhar, ler a
    mensagem -- que nomeia evento, luta e o valor ofensor -- e então consertar o mapa ou
    investigar o card. ``code`` serve a quem **age**.

    O que esta asserção **não** prova é a persistência do trabalho da autoridade: a sessão do
    request é a transacional do teste, então as promoções estão visíveis com ou sem ``commit``.
    Quem morde essa metade é ``test_services.py``, onde o ``commit`` é observável.
    """
    event_id, bout_ids = _semeia_evento_agendado(db_session, _oficial())
    fonte = _FonteEspia(
        official=_card_oficial_sem_desfecho_na_ultima_luta(),
        cito=_desfechos_da_cito_com_token_de_metodo_inventado(),
    )

    with _client(db_session, fonte) as client:
        resposta = client.post(f"/api/v1/events/{event_id}/sync")

    assert resposta.status_code == 500
    detalhe = resposta.json()["detail"]
    assert detalhe["code"] == "cito_outcome_rejected"
    assert _ROTULO_INVENTADO in detalhe["message"]
    assert str(event_id) in detalhe["message"]
    assert fonte.consultas_cito == 1
    # Nada da Cito foi escrito: a FASE 1 do fallback recusa antes da única passagem de escrita.
    ultima = _luta_persistida(db_session, bout_ids[_ULTIMA_FIGHT_ID])
    assert ultima.status is BoutStatus.SCHEDULED
    assert ultima.method is None


# --------------------------------------------------------------------------- #
# Correção da SPEC 012 -- o clique também completa o card
# --------------------------------------------------------------------------- #


def test_sync_insere_as_lutas_que_faltavam_e_as_promove_no_mesmo_clique(
    db_session: Session,
) -> None:
    """O conserto do que o humano relatou: "o botão só traz o card principal".

    A promoção **só promove linhas que existem; nunca insere**, e o acervo dos eventos recentes
    estava parcial (medido em 2026-10-15: evento 806 com 7 linhas e card de 14; UFC 335
    persistido sem nenhuma luta). Aqui o card persistido tem 3 das 12 lutas, e o clique tem de
    terminar com as 12 ``completed``.

    Inserir e promover no **mesmo** clique sai de graça do desenho: a inserção escreve a luta
    agendada e a promoção, logo depois e sobre o **mesmo** payload, grava o desfecho. Nenhum
    desfecho é fabricado na criação, e a autoridade continua sendo a única a escrever resultado.
    """
    official = _oficial()
    bout_ids = _semeia_card(db_session, official)
    # Deixa só as 3 primeiras lutas persistidas -- as outras 9 desaparecem do card, como no
    # estado real dos eventos defasados.
    for fight in official.fight_card[3:]:
        bout_id = bout_ids[fight.fight_id]
        for canto in db_session.scalars(
            select(BoutFighter).where(BoutFighter.bout_id == bout_id)
        ).all():
            db_session.delete(canto)
        luta_removida = db_session.get(Bout, bout_id)
        assert luta_removida is not None
        event_id = luta_removida.event_id
        db_session.delete(luta_removida)
    # Os lutadores do acervo ganham a data de nascimento da própria captura: ``_semeia_card``
    # os cria sem ela, e persistido-sem-data contra candidato-com-data é **ambiguidade** por
    # política de ``match_fighter_id`` (caso com teste próprio em
    # ``tests/ingestion/test_ufc_official_card_sync.py``). No acervo real a data está presente em
    # 2.588 de 2.769 lutadores, então é este o estado que o caminho de inserção encontra.
    for fight in official.fight_card:
        for da_fonte in fight.fighters:
            primeiro, ultimo = da_fonte.name.first_name, da_fonte.name.last_name
            nome = normalize_name(f"{primeiro} {ultimo}".strip())
            lutador = db_session.scalars(
                select(Fighter).where(Fighter.name_normalized == nome)
            ).one()
            lutador.date_of_birth = da_fonte.date_of_birth
    db_session.flush()
    assert (
        db_session.scalar(select(func.count()).select_from(Bout).where(Bout.event_id == event_id))
        == 3
    )
    fonte = _FonteEspia(official=official)

    with _client(db_session, fonte) as client:
        resposta = client.post(f"/api/v1/events/{event_id}/sync")

    assert resposta.status_code == 200
    assert resposta.json()["promoted"] == _FIGHTS_IN_CARD
    lutas = db_session.scalars(select(Bout).where(Bout.event_id == event_id)).all()
    assert len(lutas) == _FIGHTS_IN_CARD
    assert {luta.status for luta in lutas} == {BoutStatus.COMPLETED}
    # A autoridade foi consultada **uma** vez, e serviu os dois passos.
    assert fonte.consultas_oficial == 1
    assert fonte.consultas_cito == 0
    assert resposta.json()["quota_calls_spent"] == 0


# --------------------------------------------------------------------------- #
# A guarda de evento que ainda não aconteceu, vista pelo endpoint
# --------------------------------------------------------------------------- #


def test_sync_de_evento_por_vir_completa_o_card_sem_gastar_quota(db_session: Session) -> None:
    """O evento por vir sincroniza de graça: o card é a autoridade, a Cito não é acionada.

    O payload é a captura ``event_live_1335`` (UFC 331, ``Upcoming``) -- 13 lutas, **nenhuma**
    com desfecho publicado. Sem guarda é o pior caso do vazamento: a promoção resolve zero, as 13
    caem todas em "a autoridade não tinha", e a substituta paga seria chamada a cada clique para
    procurar desfecho de luta que não ocorreu. Os seis eventos por vir do acervo têm
    ``cito_slug``, então nada no dado os protegia.

    A data é movida para o futuro pelo relógio do **banco**: a captura é de 2026-09-19 e já é
    passado, então ancorar o caso na data dela o faria testar o contrário dele mesmo com o tempo.

    O que a resposta afirma é o desenho, não um consolo: ``promoted`` zero e ``without_outcome``
    13 porque as lutas seguem agendadas -- e ``quota_calls_spent`` zero porque não havia nada a
    comprar. O card, esse sim, fica completo.
    """
    official = _oficial(_UPCOMING_EVENT_ID)
    bout_ids = _semeia_card(db_session, official)
    luta = db_session.get(Bout, next(iter(bout_ids.values())))
    assert luta is not None
    evento = db_session.get(Event, luta.event_id)
    assert evento is not None
    evento.cito_slug = CITO_SLUG
    amanha = db_session.scalar(select(func.current_date() + 1))
    assert amanha is not None
    evento.date = amanha
    db_session.flush()
    # A Cito é preparada de propósito: assim o caso falha pelo **contador** do carregador, a
    # propriedade sob prova, em vez de por um dublê ausente levantando no lugar dele.
    fonte = _FonteEspia(official=official, cito=_desfechos_da_cito_para_a_ultima_luta())

    with _client(db_session, fonte) as client:
        resposta = client.post(f"/api/v1/events/{evento.id}/sync")

    assert resposta.status_code == 200
    assert resposta.json() == {
        "promoted": 0,
        "without_outcome": len(official.fight_card),
        "source_used": "ufc_official",
        "quota_calls_spent": 0,
    }
    assert fonte.consultas_cito == 0
    assert fonte.consultas_oficial == 1  # a autoridade é lida de graça, e serve os dois passos
    for bout_id in bout_ids.values():
        assert _luta_persistida(db_session, bout_id).status is BoutStatus.SCHEDULED
