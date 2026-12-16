"""Tradução e conversão do desfecho da fonte oficial (SPEC 012, Sprint 01).

Funções **puras**: nenhum teste deste arquivo toca banco nem rede. O que elas decidem, porém,
é o rótulo que o modelo tenta prever -- então toda falha aqui é alta e nomeada, nunca um
default.

Os payloads vêm sempre de **captura real** de ``fixtures/ufc_official/``. Quando o rótulo sob
prova não está versionado, a captura é **mutada** (``deepcopy`` + troca do valor) para um valor
que a fonte **comprovadamente publica** -- medido nos 1.355 payloads de ``.cache/ufc_official/``
(ver D-P1/D-P4 do plano). Mutar o rótulo de uma captura crua não é inventar fixture; inventar o
payload inteiro seria, e é o defeito que custou o M5 inteiro.
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from apps.bouts.enums import BoutMethod
from ingestion.ufc_official.dto import (
    UfcOfficialFight,
    UfcOfficialStatLine,
    parse_event,
    parse_fight,
)
from ingestion.ufc_official.outcome import (
    UfcOfficialOutcomeError,
    ending_time_to_seconds,
    translate_outcome,
)

_FIXTURES = Path(__file__).parent / "fixtures" / "ufc_official"

# UFC 282: o card que traz o empate real (``FightId`` 10211) e o vencedor no canto azul (10214).
_EVENT_ID = 1124
# UFC 184: o card que traz o ``Could Not Continue`` real com ``No Contest`` nos dois cantos.
_NO_CONTEST_EVENT_ID = 700
# Imavov x Borralho: a captura cujo ``FightStats`` sustenta o teste-guarda das duas conversões.
_GRANULAR_FIGHT_ID = 12204


# Till (vermelho, ``Loss``) x Du Plessis (azul, ``Win``): a luta que prova que o vencedor sai do
# desfecho e não do canto. ``FighterId`` 3599 é o Du Plessis **na fonte**.
_BLUE_WINNER_FIGHT_ID = 10214
_BLUE_WINNER_FIGHTER_ID = 3599
# UFC 282, luta principal: ``Decision - Split`` com ``Draw`` nos dois cantos (o empate real).
_DRAW_FIGHT_ID = 10211
# UFC 184, 7ª luta: ``Could Not Continue`` com ``No Contest`` nos dois cantos (o no contest real).
_NO_CONTEST_FIGHT_ID = 5176
# UFC 331: evento ``Upcoming``; nenhuma luta tem desfecho publicado.
_UPCOMING_EVENT_ID = 1335


def _raw(filename: str) -> dict[str, object]:
    """Lê uma captura verbatim do disco, exatamente como o CDN a devolveu."""
    return json.loads((_FIXTURES / filename).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _dicionario(valor: object) -> dict[str, object]:
    """Navegação tipada no payload cru -- mantém o teste fora de ``Any``."""
    assert isinstance(valor, dict)
    return valor


def _lista(valor: object) -> list[object]:
    """Navegação tipada no payload cru -- mantém o teste fora de ``Any``."""
    assert isinstance(valor, list)
    return valor


def _luta(
    event_id: int,
    fight_id: int,
    *,
    result: dict[str, object] | None = None,
    outcomes: tuple[str | None, str | None] | None = None,
    corners: tuple[str, str] | None = None,
) -> UfcOfficialFight:
    """A luta de uma captura **real**, opcionalmente mutada no desfecho.

    A mutação troca valores de uma captura crua por valores que a fonte **comprovadamente
    publica** (medidos nos 1.355 payloads do cache). É o padrão já estabelecido em
    ``test_ufc_official_contract_real_payload._com_tipo_trocado``: mutar o rótulo de um payload
    real não é inventar fixture, e é o único jeito de cobrir os 5 rótulos que nenhuma captura
    versionada traz sem capturar evento novo (D-P4).
    """
    bruto = deepcopy(_raw(f"event_live_{event_id}.json"))
    detalhe = _dicionario(bruto["LiveEventDetail"])
    alvo = next(
        luta
        for luta in (_dicionario(item) for item in _lista(detalhe["FightCard"]))
        if luta["FightId"] == fight_id
    )
    if result is not None:
        _dicionario(alvo["Result"]).update(result)
    cantos = [_dicionario(item) for item in _lista(alvo["Fighters"])]
    if outcomes is not None:
        for canto, label in zip(cantos, outcomes, strict=True):
            _dicionario(canto["Outcome"])["Outcome"] = label
    if corners is not None:
        for canto, corner in zip(cantos, corners, strict=True):
            canto["Corner"] = corner
    detalhe["FightCard"] = [alvo]
    return parse_event(bruto, event_id=event_id).fight_card[0]


# --------------------------------------------------------------------------- #
# CA-05 / CA-15 -- a conversão do relógio do desfecho e a guarda do round
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("relogio", "segundos"),
    [
        ("2:46", 166),
        ("0:00", 0),
        ("2:43", 163),
        ("0:14", 14),
        # Limite **inclusivo**: é o valor real de toda decisão nas capturas versionadas.
        ("5:00", 300),
    ],
)
def test_converte_relogio_do_desfecho_em_segundos(relogio: str, segundos: int) -> None:
    """CA-05: ``"2:46"`` vira 166 e ``"0:00"`` vira 0 -- conversão na borda, uma vez (D-04)."""
    assert ending_time_to_seconds(relogio) == segundos


def test_tempo_acima_da_duracao_do_round_falha_alto_nomeando_o_teto() -> None:
    """CA-15: ``"7:30"`` levanta, e a mensagem nomeia o teto de 300 segundos.

    É a guarda da D-07. O tempo do desfecho é **dentro do round**, e o acervo prova o teto:
    rounds 2 a 5 têm máximo exatamente 300. Sem a guarda, uma fonte que publicasse tempo
    acumulado entraria como divergência silenciosa de semântica e corromperia "finalização mais
    rápida" nos destaques -- erro que nenhum teste de contrato pegaria, porque a **forma** está
    certa.
    """
    with pytest.raises(UfcOfficialOutcomeError) as excinfo:
        ending_time_to_seconds("7:30")

    mensagem = str(excinfo.value)
    assert "7:30" in mensagem
    assert "300" in mensagem


@pytest.mark.parametrize(
    "valor",
    [
        "246",  # sem separador
        "2:4",  # segundos com um dígito
        "2:61",  # segundos fora de 00-59
        "",
        "2:46:00",
        # Padding **não** é tolerado: a varredura de 1.355 payloads viu o relógio sem espaço, e
        # aceitar uma forma que a fonte não publica é aceitar que a forma mudou sem perceber.
        " 2:46",
        166,  # número cru: a fonte publica relógio, não segundos
        None,
    ],
)
def test_formato_inesperado_do_relogio_falha_alto(valor: object) -> None:
    """CA-05: formato inesperado levanta -- nunca degrada para zero nem para nulo.

    Um tempo zerado por engano é um valor **plausível** gravado como se fosse dado real, e
    entra em "finalização mais rápida" sem nada acusar.
    """
    with pytest.raises(UfcOfficialOutcomeError):
        ending_time_to_seconds(valor)


def test_tempo_de_controle_e_tempo_do_desfecho_tem_tetos_OPOSTOS() -> None:
    """CA-15: a conversão do **controle** aceita ``"25:00"``; a do **desfecho** rejeita.

    Teste-guarda da assimetria que a sprint nomeia como risco. ``dto._para_segundos`` converte
    ``ControlTime``, que é tempo de controle **acumulado na luta** e passa de 300 legitimamente
    (até 1500 numa luta de cinco rounds). ``ending_time_to_seconds`` converte o instante
    **dentro do round** em que a luta acabou, e por isso tem teto.

    As duas convertem o mesmo formato (``"m:ss"``) e isso é exatamente o que torna a confusão
    fácil: reusar a função errada silenciaria a guarda da D-07 sem quebrar nenhum outro teste.
    O caso é montado sobre a linha real de ``FightStats`` da captura 12204, com apenas o
    ``ControlTime`` sobrescrito.
    """
    bruto = deepcopy(_raw(f"fight_live_{_GRANULAR_FIGHT_ID}.json"))
    linha = bruto["LiveFightDetail"]["FightStats"][0]  # type: ignore[index]
    linha["ControlTime"] = "25:00"

    assert UfcOfficialStatLine.model_validate(linha).control_time_seconds == 1500
    with pytest.raises(UfcOfficialOutcomeError):
        ending_time_to_seconds("25:00")


def test_relogio_real_das_capturas_converte_sem_levantar() -> None:
    """Toda luta realizada das duas capturas converte -- a guarda não é falso positivo.

    Sem esta asserção, o teto de 300 ficaria provado apenas pelo caso que ele rejeita, e um
    teto errado (por exemplo 60) passaria nos testes anteriores exatamente igual.
    """
    for event_id in (_EVENT_ID, _NO_CONTEST_EVENT_ID):
        event = parse_event(_raw(f"event_live_{event_id}.json"), event_id=event_id)
        relogios = [
            fight.result.ending_time
            for fight in event.fight_card
            if fight.result.ending_time is not None
        ]
        assert relogios
        assert all(0 <= ending_time_to_seconds(relogio) <= 300 for relogio in relogios)


def test_relogio_do_endpoint_de_luta_tambem_converte() -> None:
    """O desfecho vem igual nos dois endpoints: ``"2:43"`` da luta 10214 vira 163."""
    fight = parse_fight(_raw("fight_live_10214.json"), fight_id=10214)

    assert fight.result.ending_time is not None
    assert ending_time_to_seconds(fight.result.ending_time) == 163


# --------------------------------------------------------------------------- #
# CA-02 -- rótulo que não se traduz FALHA ALTO, nunca cai em default
# --------------------------------------------------------------------------- #


def test_rotulo_de_metodo_inventado_falha_alto_nomeando_o_rotulo() -> None:
    """CA-02: rótulo fora do mapa levanta, e a mensagem diz **qual** rótulo era.

    O mapa desta fonte não tem ramo default, e é essa ausência que o teste fixa. Com um
    ``.get(..., NO_CONTEST)`` no lugar, uma luta decidida por KO entraria como "sem resultado"
    e o relatório diria "promovida" -- o defeito que o projeto já cometeu em
    ``incremental._map_cito_method`` e quatorze vezes no M9.
    """
    luta = _luta(_EVENT_ID, _BLUE_WINNER_FIGHT_ID, result={"Method": "Teleportation"})

    with pytest.raises(UfcOfficialOutcomeError) as excinfo:
        translate_outcome(luta)

    assert "Teleportation" in str(excinfo.value)


def test_rotulo_other_e_real_e_falha_alto_mesmo_com_empate_nos_cantos() -> None:
    """RF-05: ``"Other"`` é rótulo **real** (14 lutas medidas) e levanta de propósito.

    A fonte literalmente diz "não especificado". Mapeá-lo para ``decision`` seria afirmar o que
    a fonte não disse -- e ele aparece quase sempre com ``Draw``/``Draw``, que é justamente a
    forma que tentaria o mapeamento para decisão com vencedor nulo. São 14 lutas, todas
    históricas, e esta SPEC só promove evento futuro: o custo de falhar é zero e a visibilidade
    é total.
    """
    luta = _luta(
        _EVENT_ID,
        _DRAW_FIGHT_ID,
        result={"Method": "Other"},
        outcomes=("Draw", "Draw"),
    )

    with pytest.raises(UfcOfficialOutcomeError) as excinfo:
        translate_outcome(luta)

    assert "Other" in str(excinfo.value)


# --------------------------------------------------------------------------- #
# CA-01 -- caminho feliz: os 8 rótulos que o mapa traduz
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("rotulo", "metodo"),
    [
        ("KO/TKO", BoutMethod.KO_TKO),
        ("TKO - Doctor's Stoppage", BoutMethod.KO_TKO),
        ("Submission", BoutMethod.SUBMISSION),
        ("Decision - Unanimous", BoutMethod.DECISION),
        ("Decision - Split", BoutMethod.DECISION),
        ("Decision - Majority", BoutMethod.DECISION),
        ("Decision", BoutMethod.DECISION),
        ("DQ", BoutMethod.DQ),
    ],
)
def test_traduz_os_rotulos_mapeados(rotulo: str, metodo: BoutMethod) -> None:
    """CA-01: os 8 rótulos que dizem o que aconteceu viram ``BoutMethod`` direto.

    Cobertura dos 11 rótulos medidos: ``KO/TKO``, ``Submission``, ``Decision - Unanimous`` e
    ``Decision - Split`` vêm de captura versionada; os outros quatro deste parametrize são
    mutação para valor que a fonte publica (``TKO - Doctor's Stoppage`` 156 lutas,
    ``Decision - Majority`` 119, ``Decision`` 3, ``DQ`` 35). Os três restantes --
    ``Overturned``, ``Could Not Continue`` e ``Other`` -- não entram aqui porque o rótulo
    sozinho não os decide.
    """
    luta = _luta(_EVENT_ID, _BLUE_WINNER_FIGHT_ID, result={"Method": rotulo})

    desfecho = translate_outcome(luta)

    assert desfecho is not None
    assert desfecho.method is metodo
    assert desfecho.round == 3
    assert desfecho.ending_time_seconds == 163


# --------------------------------------------------------------------------- #
# D-P1 -- o rótulo ambíguo é decidido pelo DESFECHO, nunca por si só
# --------------------------------------------------------------------------- #


def test_could_not_continue_real_com_no_contest_vira_no_contest() -> None:
    """D-P1 / CA-04: captura **real** -- rótulo ambíguo + ``No Contest`` nos dois cantos.

    7ª luta do UFC 184 (``EndingNotes`` ``"Eye Poke by Yamamoto"``). O rótulo não diz o que
    aconteceu; o desfecho diz. É a evidência versionada de que a tradução é
    ``(rótulo, desfechos) -> método``.
    """
    luta = _luta(_NO_CONTEST_EVENT_ID, _NO_CONTEST_FIGHT_ID)

    desfecho = translate_outcome(luta)

    assert desfecho is not None
    assert desfecho.method is BoutMethod.NO_CONTEST
    assert desfecho.winner_fighter_id is None
    assert desfecho.round == 2
    assert desfecho.ending_time_seconds == 157


def test_overturned_com_no_contest_vira_no_contest() -> None:
    """D-P1: ``Overturned`` (73 lutas medidas) também é decidido pelos desfechos."""
    luta = _luta(
        _NO_CONTEST_EVENT_ID,
        _NO_CONTEST_FIGHT_ID,
        result={"Method": "Overturned"},
    )

    desfecho = translate_outcome(luta)

    assert desfecho is not None
    assert desfecho.method is BoutMethod.NO_CONTEST
    assert desfecho.winner_fighter_id is None


@pytest.mark.parametrize("rotulo", ["Overturned", "Could Not Continue"])
@pytest.mark.parametrize("desfechos", [("Loss", "Win"), ("Draw", "Draw")])
def test_rotulo_ambiguo_com_desfecho_inesperado_falha_alto(
    rotulo: str, desfechos: tuple[str, str]
) -> None:
    """D-P1: o rótulo ambíguo **nunca** decide sozinho -- premissa quebrada levanta.

    ``Overturned`` sobre uma luta ``Win``/``Loss`` não é no contest: é a fonte dizendo algo que
    a medição não previu. Mapeá-lo de qualquer jeito gravaria um desfecho inventado no rótulo
    que o modelo treina.

    O caso ``Draw``/``Draw`` não é hipotético: a varredura dos 1.355 payloads achou **uma** luta
    do UFC com ``Overturned`` e ``Draw`` nos dois cantos (``FightId`` 12102, UFC Fight Night:
    Usman vs. Buckley, 2025-06-14). Ela é histórica e já está persistida, então esta SPEC nunca
    a promove -- mas se a forma reaparecer num card futuro, a falha é visível em vez de virar um
    no contest fabricado.
    """
    luta = _luta(
        _NO_CONTEST_EVENT_ID,
        _NO_CONTEST_FIGHT_ID,
        result={"Method": rotulo},
        outcomes=desfechos,
    )

    with pytest.raises(UfcOfficialOutcomeError):
        translate_outcome(luta)


# --------------------------------------------------------------------------- #
# CA-03 -- o vencedor sai do DESFECHO, nunca do canto (RF-06)
# --------------------------------------------------------------------------- #


def test_vencedor_sai_do_outcome_e_esta_no_canto_azul() -> None:
    """CA-03: Du Plessis vence no canto **azul**; o vencedor é ele, não o vermelho.

    Se o vencedor saísse do ``Corner``, esta luta devolveria Till. É o defeito exato que a ADR
    0007 existe para impedir: na Cito o canto era o desfecho renomeado, com 99,7% de vitórias do
    vermelho, e vazava o rótulo que o modelo tenta prever.
    """
    luta = _luta(_EVENT_ID, _BLUE_WINNER_FIGHT_ID)

    desfecho = translate_outcome(luta)

    assert desfecho is not None
    assert desfecho.winner_fighter_id == _BLUE_WINNER_FIGHTER_ID
    assert desfecho.method is BoutMethod.SUBMISSION


def test_inverter_o_canto_no_payload_nao_muda_o_vencedor() -> None:
    """CA-03 / RF-06: teste-guarda -- trocar ``Corner`` entre os cantos não move o vencedor.

    Este teste é o **par** do anterior, e a divisão de trabalho é precisa (verificada por
    mutação): o anterior pega uma implementação que derivasse o vencedor do canto **vermelho**;
    este pega a que derivasse do **azul** -- que é justamente a que alguém escreveria depois de
    ver esta captura, onde o azul venceu. Nenhum dos dois sozinho cobre as duas direções.
    """
    original = translate_outcome(_luta(_EVENT_ID, _BLUE_WINNER_FIGHT_ID))
    invertido = translate_outcome(_luta(_EVENT_ID, _BLUE_WINNER_FIGHT_ID, corners=("Blue", "Red")))

    assert original is not None
    assert invertido is not None
    assert invertido.winner_fighter_id == original.winner_fighter_id == _BLUE_WINNER_FIGHTER_ID


# --------------------------------------------------------------------------- #
# CA-04 -- sem nenhum "Win", o vencedor é NULO e o método carrega a informação
# --------------------------------------------------------------------------- #


def test_empate_real_e_decisao_com_vencedor_nulo() -> None:
    """CA-04 / D-P3: ``Decision - Split`` com ``Draw``/``Draw`` -> decisão sem vencedor.

    ``BoutMethod`` **não tem** ``DRAW``: o empate mora na nulabilidade do vencedor, e a Sprint
    07 da SPEC 011 já fixou isso calculando ``draws`` de ``winner_id IS NULL``. Procurar um
    ``BoutMethod.DRAW`` vendo ``Draw`` no payload é a tentação que este teste fecha.
    """
    luta = _luta(_EVENT_ID, _DRAW_FIGHT_ID)

    desfecho = translate_outcome(luta)

    assert desfecho is not None
    assert desfecho.method is BoutMethod.DECISION
    assert desfecho.winner_fighter_id is None
    assert desfecho.round == 5
    assert desfecho.ending_time_seconds == 300


# --------------------------------------------------------------------------- #
# D-P2 -- o vocabulário de ``Outcome`` é FECHADO
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "desfechos",
    [
        ("win", "Loss"),  # caixa trocada
        ("Winner", "Loss"),  # rótulo novo
        ("Win", "Defeat"),
        ("Win", None),  # desfecho nulo com ``Method`` preenchido
        (None, None),
    ],
)
def test_desfecho_fora_do_vocabulario_falha_alto(desfechos: tuple[str | None, str | None]) -> None:
    """D-P2: rótulo de desfecho fora de ``Win``/``Loss``/``Draw``/``No Contest`` levanta.

    Não é cerimônia. ``winner_fighter_id`` sai de ``label == "Win"``, então um ``"win"``
    minúsculo devolveria "nenhum vencedor" e **fabricaria um empate** em silêncio. Sondar um
    payload só mostra ``['Loss', 'Win']`` e esconde os outros dois rótulos -- a medição de
    arquivo único já induziu ao erro antes desta sprint, e o vocabulário completo só apareceu
    na varredura dos 1.355 payloads (``Win`` 11.524, ``Loss`` 11.524, ``No Contest`` 244,
    ``Draw`` 178).
    """
    luta = _luta(_EVENT_ID, _BLUE_WINNER_FIGHT_ID, outcomes=desfechos)

    with pytest.raises(UfcOfficialOutcomeError):
        translate_outcome(luta)


def test_dois_vencedores_na_mesma_luta_falha_alto() -> None:
    """D-P2: dois ``"Win"`` entre os cantos levanta -- nunca se escolhe um deles.

    Medido: zero ocorrências em 11.735 lutas com ``Method``. A guarda é barata e o alternativo
    é escolher o primeiro da lista, gravando o vencedor errado em metade dos casos.
    """
    luta = _luta(_EVENT_ID, _BLUE_WINNER_FIGHT_ID, outcomes=("Win", "Win"))

    with pytest.raises(UfcOfficialOutcomeError):
        translate_outcome(luta)


# --------------------------------------------------------------------------- #
# D-P9 -- desfecho pela metade falha alto
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("ausente", ["EndingRound", "EndingTime"])
def test_desfecho_pela_metade_falha_alto(ausente: str) -> None:
    """D-P9: ``Method`` preenchido com round **ou** tempo nulo levanta.

    Medido: nas 11.735 lutas com ``Method`` dos 1.355 payloads do cache, **zero** têm round ou
    tempo nulo -- os três sempre vêm juntos (preenchidos na luta realizada, nulos na agendada).
    A autoridade do desfecho publicando um desfecho incompleto é sinal de que a forma mudou, e
    aceitá-lo gravaria uma luta ``completed`` sem round ou sem tempo.
    """
    luta = _luta(_EVENT_ID, _BLUE_WINNER_FIGHT_ID, result={ausente: None})

    with pytest.raises(UfcOfficialOutcomeError):
        translate_outcome(luta)


# --------------------------------------------------------------------------- #
# Ausência legítima -- ``Method`` nulo é "ainda não aconteceu", nunca degradação
# --------------------------------------------------------------------------- #


def test_metodo_nulo_devolve_none_sem_levantar() -> None:
    """Luta de evento ``Upcoming``: a fonte ainda não publicou o desfecho -> ``None``.

    É o caso que o serviço reporta como ``without_outcome``. Distinguir ausência de degradação é
    o que faz a falha alta dos outros testes ser utilizável: se ``Method`` nulo levantasse,
    sincronizar um card futuro quebraria sempre e alguém relaxaria a guarda inteira.
    """
    event = parse_event(_raw(f"event_live_{_UPCOMING_EVENT_ID}.json"), event_id=_UPCOMING_EVENT_ID)

    assert event.fight_card
    assert all(translate_outcome(fight) is None for fight in event.fight_card)


def test_metodo_nulo_nao_olha_os_desfechos() -> None:
    """Com ``Method`` nulo, nem um desfecho fora do vocabulário é consultado.

    A ordem é load-bearing: sem ela, uma luta agendada cujo ``Outcome`` a fonte publicasse de
    forma estranha derrubaria a sincronização de um card que ainda não tem desfecho nenhum.
    """
    luta = _luta(
        _UPCOMING_EVENT_ID,
        parse_event(_raw(f"event_live_{_UPCOMING_EVENT_ID}.json"), event_id=_UPCOMING_EVENT_ID)
        .fight_card[0]
        .fight_id,
        outcomes=("Winner", "Winner"),
    )

    assert translate_outcome(luta) is None
