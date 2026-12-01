"""Tri préalable d'un enrichissement en masse : quels lieux ont vraiment
besoin d'être (re)synthétisés.

Pourquoi : `enrich_lieu` décide seul s'il y a du travail (empreinte des
réponses et des notes), mais il lui faut 3 requêtes par lieu pour le savoir.
Sur ~4000 lieux, le bouton admin « Régénérer les synthèses » passait plus de
20 minutes à vérifier des lieux déjà à jour ; la moindre relance de la page
(clic, connexion coupée, onglet en veille) l'interrompait et tout reprenait
du premier lieu. Ici, la même empreinte est calculée pour tous les lieux en
quelques requêtes groupées : seuls les lieux à refaire passent ensuite par
`enrich_lieu`, et une reprise après interruption ne refait que ce qui reste.

Module à part (et pas une méthode de Store) : sur Streamlit Community Cloud,
un module déjà importé n'est pas rechargé au déploiement, et lui demander un
nom nouveau fait planter la page jusqu'au « Reboot app »."""

from __future__ import annotations

from ..db.store import Store
from .enrichissement import compute_source_hash


def _notes_par_lieu(store: Store, ids: list) -> dict:
    """{tiers_lieu_id: [{"texte": …}, …]} — seul le texte entre dans l'empreinte."""
    if hasattr(store, "client"):   # Supabase : lecture groupée
        from ..db.supabase_store import _lire_tout_en_lots

        lignes = _lire_tout_en_lots(ids, lambda lot: (
            store.client.table("notes_libres").select("id,tiers_lieu_id,texte")
            .in_("tiers_lieu_id", lot).order("id")))
        out: dict = {}
        for n in lignes:
            out.setdefault(n["tiers_lieu_id"], []).append(n)
        return out
    return {i: store.get_free_text_notes(i) for i in ids}   # SQLite local : déjà rapide


def lieux_a_enrichir(store: Store, lieux: list, force: bool = False) -> list:
    """Sous-liste de `lieux` (objets TiersLieu) pour lesquels `enrich_lieu`
    ferait réellement un calcul : réponses ou notes présentes, et synthèse
    absente ou d'empreinte différente (tous, avec `force`)."""
    ids = [lieu.id for lieu in lieux]
    reponses = store.get_all_answers_by_contributeur_batch(ids)
    notes = _notes_par_lieu(store, ids)
    derives = {} if force else store.get_lieu_derive_batch(ids)
    a_faire = []
    for lieu in lieux:
        par_contributeur, notes_lieu = reponses.get(lieu.id, {}), notes.get(lieu.id, [])
        if not par_contributeur and not notes_lieu:
            continue   # rien à synthétiser
        derive = derives.get(lieu.id)
        if force or derive is None or derive.source_hash != compute_source_hash(par_contributeur, notes_lieu):
            a_faire.append(lieu)
    return a_faire
