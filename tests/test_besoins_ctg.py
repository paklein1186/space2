"""Besoins d'un lieu proposés à sa guilde ChangeTheGame (src/besoins_ctg.py)."""
from types import SimpleNamespace

import pytest

from src import besoins_ctg as b


class Rep:
    def __init__(self, code=200, text=""):
        self.status_code, self.text = code, text


@pytest.fixture
def ouvert(monkeypatch):
    monkeypatch.setenv("CTG_BESOINS_PROPOSES", "true")
    monkeypatch.setenv("CTG_SUPABASE_URL", "https://ctg.example/")
    monkeypatch.setenv("CTG_SUPABASE_ANON_KEY", "anon")


class Store:
    def __init__(self, reponses):
        self.reponses = reponses

    def get_answers(self, lieu_id):
        return self.reponses


LIEU = SimpleNamespace(id="l1", ctg_entity_id="g-123", nom="Lieu")


def test_nouveaux_besoins_sans_aucun_ni_autre():
    assert b.nouveaux_besoins(["Communication"], ["Communication", "Aide juridique", "Autre"]) == ["Aide juridique"]
    assert b.nouveaux_besoins(None, ["Aucun besoin identifié"]) == []
    assert b.nouveaux_besoins(None, "Gestion de projet") == ["Gestion de projet"]


def test_propositions_categorie_et_source():
    items = b.propositions(["Structure d'accueil de bénévoles", "Inconnu"], "  Des bras pour le chantier ", "2026-12-14")
    assert items[0] == {"kind": "besoin", "title": "Structure d'accueil de bénévoles", "category": "VOLUNTEER",
                        "source": "Entretien Space2 du 2026-12-14", "source_visibility": "interne",
                        "description": "Des bras pour le chantier"}
    assert items[1]["category"] == "GENERAL"


def test_ferme_par_defaut(monkeypatch):
    monkeypatch.delenv("CTG_BESOINS_PROPOSES", raising=False)
    appels = []
    assert b.apres_tour(Store({b.CHAMP: ["Communication"]}), LIEU, {}, "jeton", lambda *a, **k: appels.append(1)) is False
    assert appels == []


def test_envoie_seulement_les_nouveaux(ouvert):
    appels = []

    def post(url, headers, json):
        appels.append((url, headers, json))
        return Rep()

    store = Store({b.CHAMP: ["Communication", "Aide juridique"]})
    assert b.apres_tour(store, LIEU, {b.CHAMP: ["Communication"]}, "jeton", post) is True
    url, headers, corps = appels[0]
    assert url == "https://ctg.example/rest/v1/rpc/propose_lieu_needs"
    assert headers["Authorization"] == "Bearer jeton"
    assert corps["p_guild_id"] == "g-123" and [i["title"] for i in corps["p_items"]] == ["Aide juridique"]


def test_rien_sans_guilde_ni_nouveaute(ouvert):
    appels = []
    post = lambda *a, **k: appels.append(1) or Rep()  # noqa: E731
    sans_guilde = SimpleNamespace(id="l2", ctg_entity_id=None)
    assert b.apres_tour(Store({b.CHAMP: ["Communication"]}), sans_guilde, {}, "jeton", post) is False
    assert b.apres_tour(Store({b.CHAMP: ["Communication"]}), LIEU, {b.CHAMP: ["Communication"]}, "jeton", post) is False
    assert appels == []


def test_echec_ne_leve_pas(ouvert):
    def post(*a, **k):
        raise TimeoutError()
    assert b.apres_tour(Store({b.CHAMP: ["Communication"]}), LIEU, {}, "jeton", post) is False
    assert b.apres_tour(Store({b.CHAMP: ["Communication"]}), LIEU, {}, "jeton", lambda *a, **k: Rep(404, "absent")) is False


def test_repondre_appelle_apres_besoins(monkeypatch):
    """L'entretien passe au rappel les réponses d'avant le tour, puis le lieu."""
    from src.api import entretien_api as ent

    reponses = {b.CHAMP: ["Communication"]}

    class Agent:
        messages = []

        def send(self, texte):
            reponses[b.CHAMP] = ["Communication", "Aide juridique"]
            return "noté"

    class S:
        def get_answers(self, lieu_id):
            return dict(reponses)

    conv = {"id": "c1", "tiers_lieu_id": "l1", "historique": [], "role": "fondateur"}
    monkeypatch.setattr(ent, "_conversation_a_soi", lambda store, u, c: dict(conv))
    monkeypatch.setattr(ent, "conversations_du_store", lambda store: SimpleNamespace(maj=lambda *a: None))
    monkeypatch.setattr(ent, "_lieu_par_id", lambda store, i: LIEU)
    monkeypatch.setattr(ent, "_completion", lambda agent: None)
    monkeypatch.setattr(ent, "choix_rapide", lambda agent: None)
    monkeypatch.setattr(ent, "_notifier_mi_chemin", lambda *a: None)
    monkeypatch.setattr(ent, "_vue", lambda conv, *a: {"ok": True})
    vus = []
    ent.repondre(S(), "u1", "c1", "On cherche un juriste", fabrique_agent=lambda *a: Agent(),
                 apres_besoins=lambda lieu, avant: vus.append((lieu, avant)))
    assert vus == [(LIEU, {b.CHAMP: ["Communication"]})]
    assert b.nouveaux_besoins(vus[0][1][b.CHAMP], reponses[b.CHAMP]) == ["Aide juridique"]
