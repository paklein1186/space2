"""Jeux de données PUBLICS servis à l'API /ask (Changethegame).

Différence clé avec `rag_tools.reponses_long_dataframe` : ici, aucune donnée
confidentielle ni interne ne sort — réponses `confidentiel`, réponses de
contributeurs bloqués, champs réservés aux rôles internes (finances, RH...) et
identifiants de contributeurs sont tous exclus. Le module n'importe ni
Streamlit, ni Chroma, ni Voyage."""

from __future__ import annotations

import threading
import time
from typing import Optional

import pandas as pd

from ..agent.objets_ctg import organisations_ctg_dataframe
from ..db.store import Store
from ..questionnaire.resolver import campagne_completion_stats, completion_stats, country_code_for
from ..questionnaire.schema import champ_public, get_field  # noqa: F401 (champ_public ré-exporté)

# Un lieu n'est exposé à Changethegame (flux_lieux) qu'à partir de ce seuil
# de complétion du questionnaire (même mesure que la jauge de progression
# côté entretien, voir resolver.completion_stats) — en-dessous, seul un
# lieu "validé" par un vrai contributeur (voir ROLES_VALIDATION_HUMAINE)
# passe quand même. Sans ce filtre, un import en masse de lieux à peine
# renseignés (ex. recensement national BDTFL, nom/adresse seulement)
# inonderait Changethegame de fiches creuses dès sa prochaine synchronisation.
SEUIL_COMPLETION_CTG = 20

TTL_SECONDES = 300

DATASETS = {
    "lieux": {
        "description": (
            "Un lieu par ligne : nom, pays, région, latitude/longitude quand connues, puis la "
            "synthèse publique (resume, categories, activites, publics, territoire, besoins, "
            "partenaires, competences, projets, enjeux, mots_cles, besoins_mis_en_avant). Les "
            "colonnes de synthèse sont vides pour un lieu dont les réponses publiques manquent."
        ),
    },
    "organisations_ctg": {
        "description": (
            "Objets de Changethegame autres que des lieux : organisations, entités, quêtes et posts "
            "(colonne kind), avec thèmes, territoires, commune et coordonnées quand ils existent."
        ),
    },
    "activite_ctg": {
        "description": (
            "Activité publique remontée de Changethegame pour les lieux qui y sont liés : "
            "membres, discussions, mises à jour, quêtes, besoins (type, titre, texte, url, date)."
        ),
    },
    "reponses_publiques": {
        "columns": ["tiers_lieu", "pays", "region", "champ", "champ_id", "valeur"],
        "description": (
            "Réponses brutes NON confidentielles au questionnaire, format long : une ligne par "
            "(lieu, champ). Les colonnes sont toujours ces mêmes colonnes génériques — filtre sur "
            "'champ' avec 'contains' pour retrouver un sujet précis."
        ),
    },
}


CHAMPS_PROFIL = ["resume", "categories", "mots_cles", "activites", "publics", "territoire",
                 "partenaires", "competences", "projets", "enjeux", "besoins",
                 # Ajoutés le 27/11 (fiche du site Trois-Tiers) : version publique, comme les autres.
                 "gouvernance", "ressources", "modele_economique"]

# Sections de la synthèse INTERNE remises au site Trois-Tiers pour ses membres actifs (GET /lieux/{id}/interne) :
# le texte de synthèse seulement — jamais les réponses brutes, les notes libres ni les « Sources ».
SECTIONS_INTERNES = ["resume", "activites", "publics", "territoire", "gouvernance", "ressources", "besoins",
                     "modele_economique", "partenaires", "competences", "projets", "enjeux"]


def profil_public(lieu, derive, adresse=None, nombre_contributeurs=None) -> dict:
    """Vue publique d'un lieu, partagée entre le dataset `lieux` de l'agent et
    le flux GET /lieux. N'utilise que `donnees_publiques` — jamais `donnees`
    (synthèse interne, qui peut refléter des réponses confidentielles)."""
    publiques = (derive.donnees_publiques if derive else None) or {}
    profil = {
        "space2_id": lieu.id, "ctg_entity_id": lieu.ctg_entity_id, "tiers_lieu": lieu.nom,
        "pays": lieu.pays, "region": lieu.region,
        # Adresse = réponse publique (non confidentielle) telle que saisie —
        # surtout un nom de commune ; commune/code_postal viennent du
        # géocodage (voir geocoding.py, migration_010).
        "adresse": adresse, "commune": lieu.commune, "code_postal": lieu.code_postal,
        "latitude": lieu.latitude, "longitude": lieu.longitude,
        "nombre_contributeurs": nombre_contributeurs,
    }
    for cle in CHAMPS_PROFIL:
        profil[cle] = publiques.get(cle)
    if derive:
        profil["besoins_mis_en_avant"] = list(derive.besoins_mis_en_avant or [])
        profil["lien_externe"] = derive.lien_externe
        profil["photo_url"] = derive.photo_url
        # L'appel de fonds n'est public que pour les lieux choisis pour le Portfolio.
        profil["campagne"] = ({"texte": derive.campagne_texte, "objectif": derive.campagne_objectif,
                               "contact": derive.campagne_contact}
                              if derive.inclus_portfolio and derive.campagne_texte else None)
        profil["updated_at"] = derive.donnees_publiques_maj
    else:
        profil.update({"besoins_mis_en_avant": [], "lien_externe": None, "photo_url": None,
                       "campagne": None, "updated_at": None})
    return profil


def construire_datasets(store: Store) -> dict:
    lieux = store.list_tiers_lieux()
    ids = [lieu.id for lieu in lieux]
    derives = store.get_lieu_derive_batch(ids)
    reponses = store.get_public_answers_batch(ids)
    noms = {lieu.id: lieu.nom for lieu in lieux}

    lignes_lieux, lignes_reponses = [], []
    for lieu in lieux:
        profil = profil_public(lieu, derives.get(lieu.id), (reponses.get(lieu.id) or {}).get("adresse"))
        profil.pop("space2_id"), profil.pop("campagne"), profil.pop("updated_at")
        # Ajouts du 27/11 réservés au flux du site : le jeu de données de l'agent public reste tel quel (manifest).
        for cle in ("gouvernance", "ressources", "modele_economique", "nombre_contributeurs"):
            profil.pop(cle, None)
        lignes_lieux.append(profil)
        base = {"tiers_lieu": lieu.nom, "pays": lieu.pays, "region": lieu.region}
        for champ_id, valeur in (reponses.get(lieu.id) or {}).items():
            if not champ_public(champ_id):
                continue
            lignes_reponses.append({**base, "champ": get_field(champ_id).label,
                                    "champ_id": champ_id, "valeur": valeur})
    lignes_evenements = [
        {"tiers_lieu": noms[e["tiers_lieu_id"]], "type": e["type"], "titre": e["titre"],
         "texte": e["texte"], "url": e["url"], "survenu_le": e["survenu_le"]}
        for e in store.list_evenements_ctg() if e["tiers_lieu_id"] in noms
    ]
    return {
        "lieux": pd.DataFrame(lignes_lieux),
        "reponses_publiques": pd.DataFrame(
            lignes_reponses, columns=["tiers_lieu", "pays", "region", "champ", "champ_id", "valeur"]),
        "organisations_ctg": organisations_ctg_dataframe(store),
        "activite_ctg": pd.DataFrame(
            lignes_evenements, columns=["tiers_lieu", "type", "titre", "texte", "url", "survenu_le"]),
    }


# Champs d'identité du lieu : y répondre ne dit encore rien de ce qu'il fait. Une fiche qui n'a que ça
# serait vide chez ctg (pas de présentation possible).
CHAMPS_IDENTITE = {"nom_lieu", "pays", "region", "adresse", "latitude", "longitude", "code_postal", "commune"}


def a_du_contenu_public(publiques: Optional[dict]) -> bool:
    """Au moins une réponse publique non vide au-delà de l'identité du lieu."""
    return any(champ_id not in CHAMPS_IDENTITE and champ_public(champ_id) and valeur not in (None, "", [], {})
               for champ_id, valeur in (publiques or {}).items())


def _publie(lieu, reponses_par_contributeur: dict, valides: set, toutes_campagnes: list,
            publiques: Optional[dict] = None) -> bool:
    """Le lieu entre-t-il dans le flux GET /lieux ? (règle décrite dans flux_lieux)."""
    # Une entité ctg déjà créée pour ce lieu (ctg l'a lui-même poussé via
    # PUT /ctg/objects, ou une synchronisation précédente l'a déjà créée)
    # continue toujours d'être tenue à jour, quelle que soit sa
    # complétion — le seuil ne bloque que la CRÉATION de nouvelles
    # entités pour des lieux jamais encore connus de ctg.
    if lieu.ctg_entity_id:
        return True
    # Une personne qui prend la fiche en main, ou qui dit oui en entretien, ne suffit pas tant que le lieu
    # n'a rien dit de lui : sinon un entretien à peine commencé crée une fiche vide chez ctg (cas « bigre »,
    # 01/12, publié sans une seule réponse).
    if (lieu.id in valides or lieu.ctg_opt_in) and a_du_contenu_public(publiques):
        return True
    reponses: dict = {}
    for rep in (reponses_par_contributeur.get(lieu.id) or {}).values():
        reponses.update(rep)
    if any((stats := campagne_completion_stats(reponses, c.champ_ids)) and stats["pourcentage"] == 100
           for c in toutes_campagnes):
        return True
    return completion_stats(reponses, None, country_code_for(reponses.get("pays")))["pourcentage"] >= SEUIL_COMPLETION_CTG


def fiche_interne(store: Store, lieu_id: str) -> Optional[dict]:
    """Synthèse INTERNE d'un lieu (faite de toutes les réponses, confidentielles comprises), pour les membres
    actifs du site Trois-Tiers (décision de PA du 27/11). Seulement pour un lieu déjà publié dans GET /lieux ;
    seulement le texte de synthèse par section, jamais les réponses brutes, les notes ni les sources."""
    lieu = next((l for l in store.list_tiers_lieux() if l.id == lieu_id), None)
    if lieu is None:
        return None
    contrib = store.get_all_answers_by_contributeur_batch([lieu.id])
    publiques = store.get_public_answers_batch([lieu.id]).get(lieu.id)
    if not _publie(lieu, contrib, store.get_lieux_valides_par_contributeur([lieu.id]), store.list_campagnes_prioritaires(),
                   publiques):
        return None
    derive = store.get_lieu_derive_batch([lieu.id]).get(lieu.id)
    donnees = (derive.donnees if derive else None) or {}
    sections = {cle: donnees.get(cle) for cle in SECTIONS_INTERNES if donnees.get(cle)}
    if not sections:
        return None
    return {"space2_id": lieu.id, "tiers_lieu": lieu.nom, "sections": sections,
            "genere_le": derive.genere_le if derive else None}


def flux_lieux(store: Store, updated_since: Optional[str] = None) -> list:
    """Flux GET /lieux : un lieu jamais encore connu de ctg (pas de
    ctg_entity_id) n'y entre qu'à partir de SEUIL_COMPLETION_CTG % de
    complétion, sauf s'il contourne ce seuil par l'un de ces trois accès —
    jamais la totalité brute d'un import en masse à peine renseigné :
    - validé par un vrai contributeur (voir ROLES_VALIDATION_HUMAINE), à
      condition que le lieu ait au moins une réponse publique au-delà de son
      identité (a_du_contenu_public) ;
    - une campagne prioritaire (ex. KA122) entièrement répondue pour ce
      lieu — la personne a investi le temps de tout remplir, la publication
      ne doit pas en plus dépendre du hasard de sa complétion GÉNÉRALE ;
    - un accord explicite donné en entretien (voir le tool
      proposer_guilde_ctg, `ctg_opt_in`) — la personne a dit oui, inutile
      d'attendre un seuil (même condition de contenu public).
    Un lieu déjà lié à une entité ctg continue toujours d'être tenu à jour
    quelle que soit sa complétion (le seuil bloque la création, pas la
    mise à jour)."""
    lieux = store.list_tiers_lieux()
    ids = [lieu.id for lieu in lieux]
    derives = store.get_lieu_derive_batch(ids)
    adresses = store.get_public_answers_batch(ids)
    reponses_par_contributeur = store.get_all_answers_by_contributeur_batch(ids)
    valides = store.get_lieux_valides_par_contributeur(ids)
    toutes_campagnes = store.list_campagnes_prioritaires()

    profils = []
    for lieu in lieux:
        if not _publie(lieu, reponses_par_contributeur, valides, toutes_campagnes, adresses.get(lieu.id)):
            continue
        profils.append(profil_public(lieu, derives.get(lieu.id), (adresses.get(lieu.id) or {}).get("adresse"),
                                     len(reponses_par_contributeur.get(lieu.id) or {})))
    if updated_since:
        profils = [p for p in profils if not p["updated_at"] or str(p["updated_at"]) > updated_since]
    return profils


class DonneesPubliques:
    """Cache TTL des jeux de données : évite de relire toute la base à chaque
    question, tout en se rafraîchissant quand les lieux évoluent."""

    def __init__(self, store: Store, ttl: float = TTL_SECONDES):
        self.store = store
        self.ttl = ttl
        self._lock = threading.Lock()
        self._cache: Optional[dict] = None
        self._charge_a = 0.0

    def get(self) -> dict:
        with self._lock:
            if self._cache is None or time.monotonic() - self._charge_a > self.ttl:
                self._cache = construire_datasets(self.store)
                self._charge_a = time.monotonic()
            return self._cache

    def catalogue(self) -> list:
        datasets = self.get()
        return [
            {"name": nom, "columns": list(datasets[nom].columns), "row_count": len(datasets[nom]),
             "description": meta["description"]}
            for nom, meta in DATASETS.items()
        ]
