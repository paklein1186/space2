"""Synthèse publique recalculée dès qu'une réponse change (décision de PA du 13/12/2026) : un seul calcul
après une rafale d'écritures sur un même lieu, rien sans modèle disponible, jamais d'échec remonté à
l'écriture. Sans réseau.

Usage : python3 -m tests.test_synthese_differee
"""

import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.agent import enrichissement_public as ep
from src.agent import synthese_differee as sd
from src.agent.collecte_tools import CollecteToolHandler
from src.db.sqlite_store import SqliteStore
from src.db.store import LieuDerive


def check(label, condition):
    print(f"[{'OK ' if condition else 'FAIL'}] {label}")
    assert condition, label


def attendre(predicat, delai=3.0):
    fin = time.time() + delai
    while time.time() < fin and not predicat():
        time.sleep(0.02)
    return predicat()


def main():
    appels = []
    original = ep.enrichir_public
    ep.enrichir_public = lambda store, lieu_id, client=None, force=False: appels.append(lieu_id) or True
    cle_avant = os.environ.pop("ANTHROPIC_API_KEY", None)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            store = SqliteStore(db_path=str(Path(tmp) / "differee.sqlite3"))
            lieu = store.get_or_create_tiers_lieu("u1", "Ferme test")
            store.save_lieu_derive(LieuDerive(tiers_lieu_id=lieu.id, donnees={}, profil_semantique_texte="",
                                              prompt_version="v", model="m", source_hash="x"))
            fabrique = lambda: store

            check("sans modèle disponible, rien n'est programmé",
                  sd.planifier_synthese_publique(lieu.id, store_factory=fabrique, delai=0) is False)

            os.environ["ANTHROPIC_API_KEY"] = "test"
            for _ in range(5):
                sd.planifier_synthese_publique(lieu.id, store_factory=fabrique, delai=0.2)
            check("une rafale d'écritures ne garde qu'un calcul en attente", sd.en_attente() == [lieu.id])
            check("le calcul part après le délai", attendre(lambda: len(appels) == 1))
            time.sleep(0.3)
            check("un seul calcul pour toute la rafale", appels == [lieu.id])
            check("plus rien en attente", sd.en_attente() == [])

            os.environ["SYNTHESE_PUBLIQUE_IMMEDIATE"] = "0"
            check("désactivable par variable d'environnement",
                  sd.planifier_synthese_publique(lieu.id, store_factory=fabrique, delai=0) is False)
            del os.environ["SYNTHESE_PUBLIQUE_IMMEDIATE"]

            def casse():
                raise RuntimeError("base injoignable")
            check("une erreur au calcul ne remonte jamais", sd.planifier_synthese_publique(lieu.id, store_factory=casse, delai=0) is True)
            time.sleep(0.2)

            # L'entretien programme le recalcul à chaque réponse enregistrée.
            appels.clear()
            from src.questionnaire.schema import Role
            c = store.get_or_create_contributeur("u1", lieu.id, Role.AUTRE.value)
            session = store.get_or_start_session(lieu.id, c.id)
            outils = CollecteToolHandler(store, lieu.id, c.id, session, Role.AUTRE)
            programmes = []
            sd_planifier = sd.planifier_synthese_publique
            sd.planifier_synthese_publique = lambda lieu_id, *a, **k: programmes.append(lieu_id) or True
            try:
                outils.save_answer({"champ_id": "activites_principales", "valeur": "Maraîchage"})
            finally:
                sd.planifier_synthese_publique = sd_planifier
            check("une réponse d'entretien programme la synthèse publique", programmes == [lieu.id])
    finally:
        ep.enrichir_public = original
        os.environ.pop("ANTHROPIC_API_KEY", None)
        if cle_avant is not None:
            os.environ["ANTHROPIC_API_KEY"] = cle_avant


if __name__ == "__main__":
    main()
    print("Tous les tests passent.")
