"""La synthèse publique (seule sortie vers Changethegame) est rattrapée même
quand la synthèse interne est déjà à jour : un lieu ne reste plus « en cours de
complétion » côté ctg parce que son enrichissement interne a été fait avant,
ou parce qu'un premier calcul public a échoué. Sans réseau.

Usage : python3 -m tests.test_synthese_publique_rattrapage
"""

import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.agent import enrichissement, enrichissement_public
from src.db.sqlite_store import SqliteStore
from src.db.store import LieuDerive
from src.questionnaire.schema import all_fields, champ_public


def check(label, condition):
    print(f"[{'OK ' if condition else 'FAIL'}] {label}")
    assert condition, label


class FauxClient:
    def __init__(self, json_texte=None, erreur=None):
        self.json_texte, self.erreur, self.appels = json_texte, erreur, 0
        self.messages = self

    def create(self, **kwargs):
        self.appels += 1
        if self.erreur:
            raise self.erreur
        return types.SimpleNamespace(
            content=[types.SimpleNamespace(type="text", text=self.json_texte)],
            usage=types.SimpleNamespace(input_tokens=1, output_tokens=1))


def main():
    public = next(f for _, _, f in all_fields() if champ_public(f.id))
    with tempfile.TemporaryDirectory() as tmp:
        store = SqliteStore(db_path=str(Path(tmp) / "rattrapage.sqlite3"))
        lieu = store.get_or_create_tiers_lieu("u1", "Lieu Rattrapé")
        c = store.get_or_create_contributeur("c1", lieu.id, "fondateur")
        store.save_answer(lieu.id, c.id, public.id, "Un café associatif et un atelier vélo.")

        # Synthèse interne déjà à jour (même empreinte), synthèse publique absente.
        par_contributeur = store.get_all_answers_by_contributeur(lieu.id)
        notes = store.get_free_text_notes(lieu.id)
        store.save_lieu_derive(LieuDerive(
            tiers_lieu_id=lieu.id, donnees={"resume": "interne"}, profil_semantique_texte="",
            prompt_version="v1", model="m",
            source_hash=enrichissement.compute_source_hash(par_contributeur, notes)))

        # Un premier calcul public qui échoue : journalisé, n'interrompt rien.
        en_panne = FauxClient(erreur=RuntimeError("API indisponible"))
        enrichissement_public.Anthropic = lambda **kw: en_panne
        derive, recalcule = enrichissement.enrich_lieu(store, lieu.id, nom_lieu=lieu.nom)
        check("synthèse interne à jour : pas de recalcul interne", recalcule is False and derive is not None)
        check("le calcul public a bien été tenté", en_panne.appels == 1)
        check("l'échec public ne casse pas l'enrichissement", store.get_lieu_derive(lieu.id).donnees_publiques in (None, {}))

        # Passage suivant : la synthèse publique manquante est rattrapée.
        ok = FauxClient('{"resume": "Café associatif et atelier vélo.", "categories": [], "mots_cles": ["vélo"]}')
        enrichissement_public.Anthropic = lambda **kw: ok
        enrichissement.enrich_lieu(store, lieu.id, nom_lieu=lieu.nom)
        check("synthèse publique rattrapée", store.get_lieu_derive(lieu.id).donnees_publiques["resume"] == "Café associatif et atelier vélo.")

        # Et ensuite plus aucun appel tant que les réponses publiques ne changent pas.
        enrichissement.enrich_lieu(store, lieu.id, nom_lieu=lieu.nom)
        check("aucun appel de plus quand tout est à jour", ok.appels == 1)


if __name__ == "__main__":
    main()
