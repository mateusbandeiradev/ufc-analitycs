"""Teste de contrato: os DTOs da fonte oficial acompanham o **payload real** da UFC.

As fixtures que este arquivo lê são capturas **cruas e verbatim** (``curl -o``, sem ``jq``, sem
pretty-print, sem edição) de 2026-09-01T19:19:47Z contra
``https://d29dxerjsp82wz.cloudfront.net``. A procedência completa está em
``tests/ingestion/fixtures/ufc_official/README.md``.

A distinção entre este arquivo e um teste de parser não é cosmética. Durante todo o M5 a suíte
ficou verde sobre fixtures inventadas que usavam ``sigStrikes`` e ``corner`` -- campos que a
Cito nunca devolveu. Um alias que não casa degrada em silêncio para ``None``, não levanta; só um
payload real, versionado sem edição, pega esse tipo de erro. A regra empírica registrada é dura:
3 de 3 DTOs escritos sem sondar a API real estavam errados (ver a lição
``licao-dto-sem-sondagem-real-sempre-errado``).

Nenhum teste deste arquivo toca a rede: as capturas são lidas do disco.
"""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import date
from pathlib import Path

import pytest
from pydantic import BaseModel

from apps.bouts.enums import Corner
from ingestion.ufc_official.dto import (
    UfcOfficialContractError,
    UfcOfficialEvent,
    UfcOfficialFight,
    UfcOfficialFighter,
    UfcOfficialResult,
    is_absent_event_payload,
    parse_event,
    parse_fight,
)

_FIXTURES = Path(__file__).parent / "fixtures" / "ufc_official"

# UFC 282: Blachowicz vs. Ankalaev (2022-12-10). Dentro da janela da RF-03 e presente na nossa
# base (``events.id = 117``). Escolhido por ter DUAS lutas com vencedor no canto azul e um
# empate -- sem isso, o CA-03 ficaria afirmado e não demonstrado.
_EVENT_ID = 1124
# Till (vermelho, derrota) x Du Plessis (azul, VITÓRIA).
_BLUE_WINNER_FIGHT_ID = 10214
# UFC 184: Rousey vs Zingano -- a captura que prova data local != data UTC.
_LOCAL_DATE_EVENT_ID = 700
# UFC 331 (2026-09-19), ainda por acontecer: canto preenchido, desfecho nulo.
_UPCOMING_EVENT_ID = 1335
# Id acima da fronteira real de eventos: a fonte responde 200 com o envelope VAZIO.
_ABSENT_EVENT_ID = 1345

# As SEIS capturas de evento **não vazias** deste diretório (o id 1345 é o envelope vazio, que
# não tem card). A lista é explícita, e não um ``glob``, para que uma captura nova precise ser
# considerada de propósito em vez de entrar por acidente no denominador.
_EVENT_CAPTURE_IDS = (566, 700, 1002, 1073, 1124, 1335)
# Lutas somadas nessas seis capturas. Medido: ``Result`` presente em 75 de 75 (SPEC 012, D-P4).
_FIGHTS_IN_CAPTURES = 75
# UFC 184, 7ª luta do card: ``Could Not Continue`` com ``No Contest`` nos DOIS cantos. É a
# evidência **real** de que o rótulo ambíguo é desambiguado pelo desfecho (SPEC 012, D-P1).
_NO_CONTEST_FIGHT_ID = 5176
# UFC 282, luta principal: ``Decision - Split`` com ``Draw`` nos dois cantos -- o empate real
# que fixa "empate é método de decisão com vencedor nulo" (SPEC 012, D-P3).
_DRAW_FIGHT_ID = 10211


def _raw(filename: str) -> dict[str, object]:
    """Lê uma captura verbatim do disco, exatamente como o CDN a devolveu."""
    return json.loads((_FIXTURES / filename).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _raw_event(event_id: int) -> dict[str, object]:
    return _raw(f"event_live_{event_id}.json")


def _card_cru(event_id: int) -> list[dict[str, object]]:
    """O ``FightCard`` **cru** de uma captura de evento, navegado de forma tipada."""
    card = _no_caminho(_raw_event(event_id), "LiveEventDetail")["FightCard"]
    assert isinstance(card, list)
    for luta in card:
        assert isinstance(luta, dict)
    return card


def _fight_da_captura() -> UfcOfficialFight:
    """A luta Till x Du Plessis vinda do **endpoint de luta**, não do card do evento."""
    return parse_fight(
        _raw(f"fight_live_{_BLUE_WINNER_FIGHT_ID}.json"), fight_id=_BLUE_WINNER_FIGHT_ID
    )


def test_dto_valida_captura_verbatim_do_endpoint_de_evento() -> None:
    """CA-01: a captura crua de ``/api/v3/event/live/1124.json`` valida nos DTOs.

    Doze lutas, identificador e nome do evento como a fonte os devolveu -- nada normalizado.
    """
    event = parse_event(_raw_event(_EVENT_ID), event_id=_EVENT_ID)

    assert event.event_id == _EVENT_ID
    assert event.name == "UFC 282: Blachowicz vs. Ankalaev"
    assert event.status == "Final"
    assert len(event.fight_card) == 12


def test_fuso_ausente_e_real_e_nao_vira_data_utc() -> None:
    """``TimeZone`` pode vir **nulo**, e sem ele não existe data de calendário confiável.

    Medido na varredura de 2026-09-01: o id 380 (``Gladiator FC - Day 2``, ``OrganizationId``
    33, de 2004) devolve ``"TimeZone": null`` com HTTP 200. A sondagem de 24 eventos da Sprint
    008-01 não tinha alcançado nenhum caso -- por isso o campo estava declarado estrutural.

    A ausência **não** degrada para UTC: ``StartTime`` é um instante, e assumir UTC deslocaria
    o evento em um dia em todo card noturno das Américas. ``local_date`` levanta, e quem varre
    conta e nomeia o evento em vez de gravar uma data inventada.
    """
    payload = _sem_chave(_raw_event(_EVENT_ID), "LiveEventDetail.TimeZone")

    event = parse_event(payload, event_id=_EVENT_ID)

    assert event.time_zone is None
    with pytest.raises(UfcOfficialContractError):
        _ = event.local_date


def test_fuso_presente_mas_invalido_continua_falhando_alto() -> None:
    """Fuso nulo é ausência conhecida; fuso em formato estranho continua sendo quebra.

    A distinção importa: tolerar a ausência não pode virar tolerância a um ``TimeZone`` que
    mudou de formato -- esse caso ainda erra a data em silêncio se for aceito.
    """
    payload = _com_tipo_trocado(_raw_event(_EVENT_ID), "LiveEventDetail.TimeZone", "PST")

    with pytest.raises(UfcOfficialContractError):
        parse_event(payload, event_id=_EVENT_ID)


def test_promocao_do_evento_vem_do_payload_e_nao_do_nome() -> None:
    """A promoção é um campo de primeira classe (``Organization``), não uma inferência do nome.

    A fonte cobre PRIDE, WEC, Strikeforce, DREAM, K-1, DWCS e Road to UFC além do UFC, e o
    escopo do projeto é só UFC. Ter o identificador da promoção no payload torna o filtro
    **exato e barato** -- em vez de apostar que a concordância de nome descarta as outras
    promoções por acidente. Medido em 85 eventos sondados em 2026-09-01: ``Organization``
    presente em 85 de 85, com ``OrganizationId`` 1 = UFC, 2 = PRIDE, 3 = WEC, 4 = Strikeforce,
    67 = DWCS, 68 = Road to UFC.
    """
    event = parse_event(_raw_event(_EVENT_ID), event_id=_EVENT_ID)

    assert event.organization.organization_id == 1
    assert event.organization.name == "Ultimate Fighting Championship"


def test_data_de_calendario_do_evento_e_a_local_e_nao_a_utc() -> None:
    """CA-01: ``StartTime`` é um **instante UTC**; a data do evento sai dele com o fuso.

    UFC 184 começou em ``2015-03-01T00:00Z`` com ``TimeZone`` ``GMT-08:00``: a data UTC é
    2015-03-01, mas a data real do evento -- a que a nossa base registra em
    ``events.id = 438`` -- é **2015-02-28**. Usar a data UTC erraria o dia em todo evento
    noturno das Américas. É a mesma armadilha já medida na Cito (``startsAt`` UTC divergindo
    de ``eventDate`` local, ADR 0005), e é a razão de o DTO não declarar a data como um
    ``date`` cru vindo do payload.
    """
    event = parse_event(_raw_event(_LOCAL_DATE_EVENT_ID), event_id=_LOCAL_DATE_EVENT_ID)

    assert event.start_time.date() == date(2015, 3, 1)
    assert event.time_zone == "GMT-08:00"
    assert event.local_date == date(2015, 2, 28)


def test_corner_e_outcome_sao_campos_distintos() -> None:
    """CA-03: o canto não é o desfecho renomeado -- há vencedor no canto azul na captura.

    É a razão de ser da SPEC 008: o ``corner`` da Cito mede 99,7% de vitórias do vermelho (ver
    ``licao-corner-cito-e-desfecho-nao-canto``) e, contra o canto verdadeiro, acerta 56,3% --
    vazava o rótulo que o modelo tenta prever. Se esta asserção passar a falhar, a fonte oficial
    regrediu para o mesmo defeito e a slice inteira perde o sentido.
    """
    event = parse_event(_raw_event(_EVENT_ID), event_id=_EVENT_ID)
    bout = next(fight for fight in event.fight_card if fight.fight_id == _BLUE_WINNER_FIGHT_ID)
    by_corner = {fighter.corner: fighter for fighter in bout.fighters}

    assert set(by_corner) == {Corner.RED, Corner.BLUE}
    assert by_corner[Corner.BLUE].name.last_name == "Du Plessis"
    assert by_corner[Corner.BLUE].outcome.label == "Win"
    assert by_corner[Corner.RED].name.last_name == "Till"
    assert by_corner[Corner.RED].outcome.label == "Loss"


def test_outcome_admite_empate_e_nao_e_booleano_do_canto() -> None:
    """CA-03: a luta principal da captura terminou em ``Draw`` nos DOIS cantos.

    Um terceiro valor de desfecho, idêntico nos dois lados, falsifica por construção qualquer
    leitura de ``Outcome`` como "vencedor" derivado do canto.
    """
    event = parse_event(_raw_event(_EVENT_ID), event_id=_EVENT_ID)
    main_event = next(fight for fight in event.fight_card if fight.fight_id == 10211)

    assert {fighter.outcome.label for fighter in main_event.fighters} == {"Draw"}
    assert {fighter.corner for fighter in main_event.fighters} == {Corner.RED, Corner.BLUE}


def test_canto_existe_antes_do_desfecho_em_evento_futuro() -> None:
    """CA-03: em evento ``Upcoming`` o canto está preenchido e o desfecho está **nulo**.

    A prova mais forte de que um campo não é derivado do outro: a UFC publica o canto de cada
    lutador antes de a luta acontecer, e o objeto ``Outcome`` vem presente com ``OutcomeId`` e
    ``Outcome`` nulos. Um DTO que declarasse o desfecho como obrigatório -- a leitura ingênua,
    e a que o esboço do plano trazia -- quebraria em todo evento futuro.
    """
    event = parse_event(_raw_event(_UPCOMING_EVENT_ID), event_id=_UPCOMING_EVENT_ID)

    assert event.status == "Upcoming"
    for fight in event.fight_card:
        assert {fighter.corner for fighter in fight.fighters} == {Corner.RED, Corner.BLUE}
        for fighter in fight.fighters:
            assert fighter.outcome.label is None
            assert fighter.outcome.outcome_id is None


def test_result_e_estrutural_em_todas_as_lutas_das_capturas() -> None:
    """SPEC 012 / D-P4: ``Result`` está presente em **75 de 75** lutas das seis capturas.

    É esta medição que autoriza declarar o objeto ``Result`` **estrutural** no DTO (ausência da
    chave falha alto) com os campos **dentro** dele opcionais -- a mesma assimetria que
    ``Outcome`` já tem. Fosse o objeto opcional, um rename degradaria para ``None`` e toda luta
    passaria a "sem desfecho" em silêncio: a luta nunca seria promovida e nada acusaria o erro.
    """
    lutas = [luta for event_id in _EVENT_CAPTURE_IDS for luta in _card_cru(event_id)]

    assert len(lutas) == _FIGHTS_IN_CAPTURES
    assert all("Result" in luta for luta in lutas)


def test_result_cru_do_endpoint_de_luta_nao_e_traduzido_nem_convertido() -> None:
    """SPEC 012: o DTO expõe rótulo, round e relógio **crus** -- o tempo ainda é string.

    A tradução para ``BoutMethod`` e a conversão de ``"m:ss"`` a segundos vivem em
    ``ingestion.ufc_official.outcome``, porque são domínio e não forma de payload (D-P5). Se
    esta asserção passar a ver um inteiro em ``ending_time``, a conversão migrou para a borda
    errada -- e com ela a guarda de duração do round, que é o que impede divergência silenciosa
    de semântica entre fontes.
    """
    fight = _fight_da_captura()

    assert fight.result.method_label == "Submission"
    assert fight.result.ending_round == 3
    assert fight.result.ending_time == "2:43"


def test_desfecho_ausente_permanece_nulo_em_evento_futuro() -> None:
    """SPEC 012: em evento ``Upcoming`` os três campos do ``Result`` vêm **nulos**, nunca zero.

    Treze de treze lutas de ``event_live_1335``. Ausência é a fonte dizendo "esta luta ainda não
    aconteceu", e é o caso que o serviço de promoção reporta como ``without_outcome`` em vez de
    tratar como erro. Um ``ending_round`` que viesse 0 por default seria um round plausível
    gravado como se fosse dado real.
    """
    event = parse_event(_raw_event(_UPCOMING_EVENT_ID), event_id=_UPCOMING_EVENT_ID)

    assert len(event.fight_card) == 13
    for fight in event.fight_card:
        assert fight.result.method_label is None
        assert fight.result.ending_round is None
        assert fight.result.ending_time is None


def test_no_contest_real_traz_rotulo_ambiguo_com_desfecho_que_o_desambigua() -> None:
    """SPEC 012 / D-P1: ``Could Not Continue`` **não diz** o que aconteceu; o desfecho diz.

    Captura real (UFC 184, 7ª luta, ``EndingNotes`` ``"Eye Poke by Yamamoto"``): o rótulo é
    ambíguo e os dois cantos vêm ``No Contest``. É a evidência versionada de que a tradução tem
    de ser ``(rótulo, desfechos) -> método``, nunca rótulo sozinho -- e é por isso que o mapa de
    ``outcome.py`` não pode ter ramo default.
    """
    event = parse_event(_raw_event(_LOCAL_DATE_EVENT_ID), event_id=_LOCAL_DATE_EVENT_ID)
    fight = next(f for f in event.fight_card if f.fight_id == _NO_CONTEST_FIGHT_ID)

    assert fight.result.method_label == "Could Not Continue"
    assert fight.result.ending_round == 2
    assert fight.result.ending_time == "2:37"
    assert {fighter.outcome.label for fighter in fight.fighters} == {"No Contest"}


def test_empate_real_e_decisao_com_draw_nos_dois_cantos() -> None:
    """SPEC 012 / D-P3: o empate chega como método de **decisão** com ``Draw`` nos dois cantos.

    ``BoutMethod`` não tem ``DRAW`` (ver o docstring de ``apps.bouts.enums``): empate é
    ``method='decision'`` com ``winner_id`` nulo. Esta captura é o que torna o CA-04 demonstrado
    em vez de afirmado -- sem nenhum ``"Win"`` entre os cantos, não há vencedor a derivar.
    """
    event = parse_event(_raw_event(_EVENT_ID), event_id=_EVENT_ID)
    fight = next(f for f in event.fight_card if f.fight_id == _DRAW_FIGHT_ID)

    assert fight.result.method_label == "Decision - Split"
    assert fight.result.ending_round == 5
    assert fight.result.ending_time == "5:00"
    assert {fighter.outcome.label for fighter in fight.fighters} == {"Draw"}


def test_id_inexistente_e_200_com_envelope_vazio_e_nao_404() -> None:
    """Ausência na fonte é ``{"LiveEventDetail": {}}`` com **HTTP 200**, nunca 404.

    Medido em 2026-09-01 nos ids 0, 1344, 1345, 1350, 1400, 2000, 5000 e 99999: todos
    respondem 200 com o envelope vazio, enquanto 1343 ainda é um evento real. É a forma como
    esta fonte diz "este id não existe" -- e a razão de a varredura precisar de um teste de
    ausência **antes** da validação: sem ele, o primeiro id acima da fronteira derrubaria a
    execução inteira como se a fonte tivesse mudado de contrato.
    """
    assert is_absent_event_payload(_raw_event(_ABSENT_EVENT_ID))
    assert not is_absent_event_payload(_raw_event(_EVENT_ID))


def test_envelope_vazio_falha_alto_se_chegar_a_ser_validado() -> None:
    """O envelope vazio **não** é um DTO meio preenchido: validá-lo levanta (RF-10).

    Este teste é o par do anterior e prova por que a ordem importa: a ausência precisa ser
    reconhecida como ausência antes da borda, porque para a borda ela é indistinguível de um
    evento a que faltassem todos os campos estruturais.
    """
    with pytest.raises(UfcOfficialContractError):
        parse_event(_raw_event(_ABSENT_EVENT_ID), event_id=_ABSENT_EVENT_ID)


def test_evento_parcialmente_preenchido_nao_e_ausencia() -> None:
    """Um ``LiveEventDetail`` **não vazio** nunca é lido como ausência -- falha alto.

    A distinção é estreita de propósito: só o objeto rigorosamente vazio significa "não
    existe". Um evento que perdesse ``FightCard`` mas mantivesse ``EventId`` é quebra de
    contrato, e tratá-lo como ausência esconderia a quebra atrás de um número de cobertura.
    """
    payload = {"LiveEventDetail": {"EventId": 1345}}

    assert not is_absent_event_payload(payload)
    with pytest.raises(UfcOfficialContractError):
        parse_event(payload, event_id=1345)


def test_dto_valida_captura_verbatim_do_endpoint_de_luta() -> None:
    """CA-01: a captura crua de ``/api/v3/fight/live/10214.json`` valida nos DTOs.

    O endpoint de luta repete a mesma forma de ``Fighters[]`` do card do evento (conjunto de
    chaves idêntico, medido), então os dois caminhos compartilham ``UfcOfficialFighter``. O
    objeto de luta, esse, diverge: acrescenta ``Event``, ``OfficialStats``, ``FightStats`` e
    ``RoundStats``, e não tem ``FightNightTracking``.
    """
    fight = parse_fight(
        _raw(f"fight_live_{_BLUE_WINNER_FIGHT_ID}.json"), fight_id=_BLUE_WINNER_FIGHT_ID
    )

    assert fight.fight_id == _BLUE_WINNER_FIGHT_ID
    assert len(fight.fighters) == 2


def test_endpoint_de_luta_tambem_separa_canto_de_desfecho() -> None:
    """CA-03: a mesma distinção vale no endpoint de luta -- vencedor no canto azul."""
    fight = parse_fight(
        _raw(f"fight_live_{_BLUE_WINNER_FIGHT_ID}.json"), fight_id=_BLUE_WINNER_FIGHT_ID
    )
    by_corner = {fighter.corner: fighter for fighter in fight.fighters}

    assert set(by_corner) == {Corner.RED, Corner.BLUE}
    assert by_corner[Corner.BLUE].outcome.label == "Win"
    assert by_corner[Corner.RED].outcome.label == "Loss"


def test_antropometria_chega_na_unidade_da_borda_sem_conversao() -> None:
    """CA-04: a fonte devolve polegadas e libras; o DTO preserva a unidade no nome.

    A conversão para cm/kg é da Sprint 008-05. Converter aqui esconderia a unidade da borda --
    foi assim que a Cito devolveu polegadas onde o DTO esperava centímetros e passou
    despercebido até a SPEC 007.

    O alcance de Darren Till é ``74.5``: **meia polegada**. Além de provar que o valor não foi
    convertido (74,5 pol = 189,2 cm), prova que arredondar para inteiro na borda perderia
    informação real da fonte.
    """
    fight = parse_fight(
        _raw(f"fight_live_{_BLUE_WINNER_FIGHT_ID}.json"), fight_id=_BLUE_WINNER_FIGHT_ID
    )
    by_corner = {fighter.corner: fighter for fighter in fight.fighters}
    till = by_corner[Corner.RED]

    assert till.reach_inches == 74.5
    assert till.height_inches == 72.0
    assert till.weight_lbs == 185.0
    assert till.date_of_birth == date(1992, 12, 24)
    assert till.stance == "Southpaw"


def test_alcance_ausente_permanece_nulo() -> None:
    """CA-04: ``Reach`` falta em 50 de 450 lutadores sondados; ausência permanece **nula**.

    Nunca zero, nunca sentinela -- um alcance zero entraria como valor plausível numa feature
    numérica e envenenaria o modelo em silêncio.
    """
    event = parse_event(_raw_event(_LOCAL_DATE_EVENT_ID), event_id=_LOCAL_DATE_EVENT_ID)
    sem_alcance = [
        fighter
        for fight in event.fight_card
        for fighter in fight.fighters
        if fighter.reach_inches is None
    ]

    assert {fighter.name.last_name for fighter in sem_alcance} == {"Salazar", "Torres"}
    # A ausência é do alcance especificamente: altura e peso dos mesmos lutadores vieram.
    assert all(fighter.height_inches is not None for fighter in sem_alcance)
    assert all(fighter.weight_lbs is not None for fighter in sem_alcance)


def _sem_chave(payload: dict[str, object], caminho: str) -> dict[str, object]:
    """Copia a captura removendo uma chave estrutural indicada por caminho pontilhado."""
    mutado = deepcopy(payload)
    alvo, _, chave = caminho.rpartition(".")
    _no_caminho(mutado, alvo).pop(chave)
    return mutado


def _com_tipo_trocado(payload: dict[str, object], caminho: str, valor: object) -> dict[str, object]:
    """Copia a captura trocando o **tipo** do valor em um caminho pontilhado."""
    mutado = deepcopy(payload)
    alvo, _, chave = caminho.rpartition(".")
    _no_caminho(mutado, alvo)[chave] = valor
    return mutado


def _no_caminho(payload: object, caminho: str) -> dict[str, object]:
    """Navega um caminho pontilhado (índice numérico entra em lista) até um objeto."""
    atual = payload
    for parte in filter(None, caminho.split(".")):
        atual = atual[int(parte)] if isinstance(atual, list) else atual[parte]  # type: ignore[index]
    assert isinstance(atual, dict)
    return atual


_PRIMEIRO_LUTADOR = "LiveEventDetail.FightCard.0.Fighters.0"


@pytest.mark.parametrize(
    "caminho",
    [
        "LiveEventDetail.FightCard",
        "LiveEventDetail.EventId",
        "LiveEventDetail.StartTime",
        "LiveEventDetail.Organization",
        "LiveEventDetail.Organization.OrganizationId",
        "LiveEventDetail.FightCard.0.Fighters",
        f"{_PRIMEIRO_LUTADOR}.Corner",
        f"{_PRIMEIRO_LUTADOR}.Outcome",
        # SPEC 012: o objeto ``Result`` é estrutural (75 de 75 lutas medidas). Os campos dentro
        # dele são nulos em luta não realizada, mas o objeto nunca falta.
        "LiveEventDetail.FightCard.0.Result",
    ],
)
def test_campo_estrutural_ausente_falha_alto(caminho: str) -> None:
    """CA-02 / RF-10: ausência estrutural vira exceção tipada, nunca ``None`` silencioso.

    Um campo que some da fonte precisa **parar a ingestão**, não degradar para nulo: a coluna
    afetada aqui é o canto, que é o alvo do modelo.
    """
    payload = _sem_chave(_raw_event(_EVENT_ID), caminho)

    with pytest.raises(UfcOfficialContractError):
        parse_event(payload, event_id=_EVENT_ID)


@pytest.mark.parametrize(
    ("caminho", "valor"),
    [
        ("LiveEventDetail.EventId", "1124"),
        (f"{_PRIMEIRO_LUTADOR}.Height", "74.0"),
        (f"{_PRIMEIRO_LUTADOR}.Reach", "78"),
        (f"{_PRIMEIRO_LUTADOR}.FighterId", "2300"),
        ("LiveEventDetail.FightCard", {"0": "nao e uma lista"}),
        ("LiveEventDetail.Name", 1124),
        # SPEC 012: o round do desfecho é número na fonte; string aqui significa forma mudada.
        ("LiveEventDetail.FightCard.0.Result.EndingRound", "3"),
    ],
)
def test_tipo_trocado_falha_alto_sem_coercao_silenciosa(caminho: str, valor: object) -> None:
    """CA-02 / RF-10: trocar o tipo de um campo **estoura**, não é coagido em silêncio.

    A validação lax do Pydantic aceitaria ``"5"`` onde se espera número e a mudança de contrato
    passaria despercebida -- exatamente a classe de erro que ficou meses invisível no M5. É este
    teste que decide a configuração estrita dos DTOs.
    """
    payload = _com_tipo_trocado(_raw_event(_EVENT_ID), caminho, valor)

    with pytest.raises(UfcOfficialContractError):
        parse_event(payload, event_id=_EVENT_ID)


def test_canto_com_rotulo_desconhecido_falha_alto() -> None:
    """CA-03: rótulo de canto fora de ``Red``/``Blue`` levanta -- nunca vira canto default.

    Um canto inventado grava dado falso na coluna que o modelo tenta prever; dado falso é pior
    que dado ausente.
    """
    payload = _com_tipo_trocado(_raw_event(_EVENT_ID), f"{_PRIMEIRO_LUTADOR}.Corner", "Purple")

    with pytest.raises(UfcOfficialContractError):
        parse_event(payload, event_id=_EVENT_ID)


def test_fuso_em_formato_desconhecido_falha_alto() -> None:
    """CA-02: ``TimeZone`` fora de ``GMT±HH:MM`` levanta em vez de degradar para UTC.

    Degradar para UTC deslocaria o evento em um dia (ver o caso do UFC 184) e a janela da RF-03
    passaria a ser decidida sobre a data errada.
    """
    payload = _com_tipo_trocado(_raw_event(_EVENT_ID), "LiveEventDetail.TimeZone", "PST")

    with pytest.raises(UfcOfficialContractError):
        parse_event(payload, event_id=_EVENT_ID)


def test_mensagem_de_erro_nomeia_o_identificador_e_o_endpoint() -> None:
    """CA-02: sem o id e o endpoint na mensagem, um erro de contrato vira caça ao tesouro.

    A Slice 02 varre centenas de ids; o log precisa dizer qual deles quebrou.
    """
    payload = _sem_chave(_raw_event(_EVENT_ID), "LiveEventDetail.FightCard")

    with pytest.raises(UfcOfficialContractError) as excinfo:
        parse_event(payload, event_id=_EVENT_ID)

    mensagem = str(excinfo.value)
    assert str(_EVENT_ID) in mensagem
    assert "event/live" in mensagem


def test_fixture_e_captura_crua_e_nao_forma_reconstruida() -> None:
    """CA-01: sobra payload que o DTO não declara -- prova de que não veio de um dump.

    Lição da SPEC 007: o ``.cache/`` da Cito guardava a forma DESSERIALIZADA, e por isso uma
    quebra de contrato ficou meses invisível. Uma fixture "limpa", com exatamente os campos que
    o DTO conhece, é indistinguível de uma fixture inventada -- e passaria neste arquivo inteiro
    sem nunca ter tocado a API real.
    """
    raw_event = _no_caminho(_raw_event(_EVENT_ID), "LiveEventDetail")
    raw_fight = _no_caminho(_raw_event(_EVENT_ID), "LiveEventDetail.FightCard.0")
    raw_fighter = _no_caminho(_raw_event(_EVENT_ID), _PRIMEIRO_LUTADOR)
    raw_result = _no_caminho(_raw_event(_EVENT_ID), "LiveEventDetail.FightCard.0.Result")
    raw_do_endpoint_de_luta = _no_caminho(
        _raw(f"fight_live_{_BLUE_WINNER_FIGHT_ID}.json"), "LiveFightDetail"
    )

    assert set(raw_event) - _aliases(UfcOfficialEvent), "captura de evento suspeita de reconstrução"
    assert set(raw_fight) - _aliases(UfcOfficialFight), "captura de luta suspeita de reconstrução"
    assert set(raw_fighter) - _aliases(UfcOfficialFighter), (
        "captura de canto suspeita de reconstrução"
    )
    # SPEC 012: a guarda vale **dentro** do ``Result`` também. A fonte publica ali o golpe, o
    # alvo, a posição, a finalização, as notas e as súmulas dos juízes; o DTO declara três
    # campos. Uma captura que tivesse só esses três seria indistinguível de uma inventada.
    assert set(raw_result) - _aliases(UfcOfficialResult), (
        "captura de desfecho suspeita de reconstrução"
    )
    # ``FightStats``/``RoundStats`` são o portão condicional da Slice 07: existem na captura e o
    # DTO desta slice deliberadamente não os declara.
    assert {"FightStats", "RoundStats"} <= set(raw_do_endpoint_de_luta)


def _aliases(modelo: type[BaseModel]) -> set[str]:
    """Chaves do payload que o DTO declara -- alias quando há, nome do campo quando não."""
    return {field.alias or nome for nome, field in modelo.model_fields.items()}
