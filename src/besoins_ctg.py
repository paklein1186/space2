"""Besoins d'un lieu proposés à ChangeTheGame (décision de PA du 14/12/2026).

ChangeTheGame est la source des besoins : un besoin vit dans une quête (le chantier), jamais
seul. Quand un entretien mené depuis troistiers.space fait apparaître de nouveaux besoins
(« De quels types de soutien auriez-vous besoin… », champ types_soutien_souhaites), Space2 les
envoie à la guilde ChangeTheGame du lieu (lieu.ctg_entity_id), au nom de la personne (son jeton
CTG, déjà vérifié par l'entretien). ChangeTheGame les range comme propositions dans « Mon espace ›
Mon assistant » avec une quête suggérée ; une personne du lieu choisit la quête (ou en crée une)
et publie. Rien n'est publié par Space2.

Fermé par défaut : il faut CTG_BESOINS_PROPOSES=true et la fonction propose_lieu_needs côté
ChangeTheGame (fiche : troistiers-site, docs/besoins/besoins-lieux-ctg.md). Un échec n'arrête
jamais l'entretien : il est seulement journalisé.
"""

from __future__ import annotations

import logging
import os
from datetime import date
from typing import Callable, Optional

CHAMP = "types_soutien_souhaites"
PRECISION = "demande_specifique"
SANS_BESOIN = {"Aucun besoin identifié", "Autre"}

# Catégorie de besoin de ChangeTheGame (quest_needs.category) suggérée pour chaque option.
CATEGORIES = {
    "Plan financier et pérennisation": "FUNDING",
    "Gestion financière, administrative et comptabilité": "SKILLS",
    "Communication": "VISIBILITY",
    "Ancrage territorial / partenariats": "PARTNERSHIPS",
    "Mise en réseau avec d'autres tiers-lieux": "PARTNERSHIPS",
    "Structure d'accueil de bénévoles": "VOLUNTEER",
    "Usages d'outils numériques": "TOOLS",
    "Montée en compétence de l'équipe": "MENTORSHIP",
    "Gouvernance / gestion de collectif": "MENTORSHIP",
    "Médiation de conflits": "MENTORSHIP",
    "Repenser l'organisationnel et les processus de décision": "MENTORSHIP",
    "Aide juridique": "SKILLS",
    "Gestion de projet": "SKILLS",
}

_log = logging.getLogger("space2.besoins_ctg")


def actif() -> bool:
    return os.environ.get("CTG_BESOINS_PROPOSES", "").strip().lower() == "true"


def _liste(valeur) -> list:
    if isinstance(valeur, list):
        return [str(v).strip() for v in valeur if str(v).strip()]
    if isinstance(valeur, str) and valeur.strip():
        return [valeur.strip()]
    return []


def nouveaux_besoins(avant, apres) -> list:
    """Les besoins cochés maintenant qui ne l'étaient pas avant (dans l'ordre), sans « Aucun » ni « Autre »."""
    deja = set(_liste(avant))
    return [b for b in _liste(apres) if b not in deja and b not in SANS_BESOIN]


def propositions(besoins: list, precision: Optional[str] = None, jour: Optional[str] = None) -> list:
    """Les propositions envoyées à ChangeTheGame (20 au plus, comme propose_quest_items)."""
    jour = jour or date.today().isoformat()
    detail = (precision or "").strip()[:2000] or None
    items = []
    for b in besoins[:20]:
        item = {"kind": "besoin", "title": b[:200], "category": CATEGORIES.get(b, "GENERAL"),
                "source": f"Entretien Space2 du {jour}", "source_visibility": "interne"}
        if detail:
            item["description"] = detail
        items.append(item)
    return items


def envoyer(jeton: str, guild_id: str, items: list, http_post: Optional[Callable] = None) -> bool:
    """Appelle propose_lieu_needs chez ChangeTheGame au nom de la personne. Ne lève jamais."""
    url = os.environ.get("CTG_SUPABASE_URL", "").rstrip("/")
    cle = os.environ.get("CTG_SUPABASE_ANON_KEY", "")
    if not (actif() and url and cle and jeton and guild_id and items):
        return False
    if http_post is None:
        import httpx
        http_post = lambda u, headers, json: httpx.post(u, headers=headers, json=json, timeout=15.0)  # noqa: E731
    try:
        r = http_post(f"{url}/rest/v1/rpc/propose_lieu_needs",
                      headers={"apikey": cle, "Authorization": f"Bearer {jeton}", "Content-Type": "application/json"},
                      json={"p_guild_id": guild_id, "p_items": items, "p_origin": "space2"})
        if r.status_code >= 300:
            _log.warning("Besoins non proposés à ChangeTheGame (%s) : %s", r.status_code, (r.text or "")[:300])
            return False
        return True
    except Exception as exc:  # réseau, délai : l'entretien continue
        _log.warning("Besoins non proposés à ChangeTheGame : %s", type(exc).__name__)
        return False


def apres_tour(store, lieu, avant: dict, jeton: Optional[str], http_post: Optional[Callable] = None) -> bool:
    """À appeler après un tour d'entretien : envoie les besoins apparus pendant ce tour, s'il y en a."""
    if not (actif() and lieu is not None and getattr(lieu, "ctg_entity_id", None) and jeton):
        return False
    try:
        apres = store.get_answers(lieu.id) or {}
    except Exception:
        _log.warning("Réponses du lieu illisibles : besoins non proposés")
        return False
    nouveaux = nouveaux_besoins((avant or {}).get(CHAMP), apres.get(CHAMP))
    if not nouveaux:
        return False
    return envoyer(jeton, lieu.ctg_entity_id, propositions(nouveaux, apres.get(PRECISION)), http_post)
