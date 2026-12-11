"""Dossier PDF d'un lieu pour une campagne : ordre de la campagne, réponses de
tous les contributeurs, questions libres relues dans leurs notes, question
conditionnelle omise quand elle ne s'applique pas, aucune autre note. Sans réseau.

Usage : python3 -m tests.test_export_dossier
"""

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.db.sqlite_store import SqliteStore
from src.db.store import CampagnePrioritaire
from src.export_dossier import SECTION_NOTES_LIBRES, dossier_campagne_pdf, nom_fichier, questions_reponses


def check(label, condition):
    print(f"[{'OK ' if condition else 'FAIL'}] {label}")
    assert condition, label


def main():
    campagne = CampagnePrioritaire(
        titre="Spaces for Life — KA122", code="ka122", date_debut="2026-11-01", date_fin="2027-01-31",
        champ_ids=["pitch", "eco_coince", "fundraising", "plan", "libre::Combien de bénévoles ?", "langues"])
    with tempfile.TemporaryDirectory() as tmp:
        store = SqliteStore(db_path=str(Path(tmp) / "dossier.sqlite3"))
        lieu = store.get_or_create_tiers_lieu("u1", "Ferme Test")
        a = store.get_or_create_contributeur("a", lieu.id, "fondateur")
        b = store.get_or_create_contributeur("b", lieu.id, "equipe")
        store.save_answer(lieu.id, a.id, "pitch", "Une ferme ouverte.")
        store.save_answer(lieu.id, b.id, "eco_coince", ["Diversification des revenus"])
        store.save_answer(lieu.id, b.id, "langues", ["FR", "EN"])
        store.save_free_text_note(lieu.id, b.id, SECTION_NOTES_LIBRES, "Combien de bénévoles ?\n→ Une douzaine")
        store.save_free_text_note(lieu.id, b.id, "note_admin", "SECRET interne")

        lignes = questions_reponses(store, lieu.id, campagne)
        questions = [q for q, _ in lignes]
        reponses = dict(lignes)
        check("réponse d'un contributeur", reponses.get("Décrivez votre lieu en 2-3 phrases") == "Une ferme ouverte.")
        check("liste lisible", reponses.get("Langue(s) de travail") == "FR · EN")
        check("question libre relue dans sa note", reponses.get("Combien de bénévoles ?") == "Une douzaine")
        check("question conditionnelle non applicable omise",
              not any(q.startswith("Projet d'investissement") for q in questions))
        check("question sans réponse gardée", reponses.get("Où voulez-vous être dans 2-3 ans ?", "x") is None)
        check("ordre de la campagne", questions[0].startswith("Décrivez") and questions[-1].startswith("Langue"))

        pdf = dossier_campagne_pdf(store, lieu.id, "Ferme Test", campagne)
        check("PDF produit", pdf.startswith(b"%PDF") and len(pdf) > 1000)
        check("aucune autre note dans le dossier", not any("SECRET" in (r or "") for _, r in lignes))
        check("nom de fichier", nom_fichier("Ferme Test", campagne) == "Ferme-Test_ka122.pdf")


if __name__ == "__main__":
    main()
