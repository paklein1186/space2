"""Synthèse PUBLIQUE d'un lieu — la seule qui sorte vers l'API et Changethegame.

Contrairement à `enrichissement.enrich_lieu` (qui lit toutes les réponses, y
compris confidentielles ou réservées aux rôles internes), celle-ci ne reçoit
que : les réponses non confidentielles, hors contributeurs bloqués, portant
sur des champs publics (voir schema.champ_public), plus les notes tirées de
pages web PUBLIQUES (section NOTE_SECTION_WEB_PUBLIC). Les autres notes libres
restent exclues : elles n'ont aucun marqueur de confidentialité, et peuvent
venir d'un document déposé, d'une note admin ou d'un lien privé (Google Doc).
Un appel Haiku par lieu, ignoré tant que ces sources n'ont pas changé.

Rattrapage en masse : python3 -m src.agent.enrichissement_public [--tous] [--force] [--max N]
Par défaut, les lieux publiés vers Changethegame (flux GET /lieux) seulement ; --tous pour tous les lieux.
Un lieu sans aucun enrichissement passe d'abord par l'enrichissement complet (interne puis public)."""

from __future__ import annotations

import hashlib
import json
import sys
from typing import Optional

from anthropic import Anthropic

from ..db.store import Store
from ..questionnaire.schema import CATEGORIES_POSSIBLES, champ_public, get_field
from .usage import log_usage

MODEL = "claude-haiku-4-5"

# Notes dont le contenu vient d'une page web publique (site du lieu, article de
# presse, page d'un réseau) : déjà publiques par nature, elles peuvent nourrir la
# synthèse publique. Chaque note cite son URL. Volontairement distincte de
# web_crawl.NOTE_SECTION_CRAWL, qui reçoit aussi les liens collés par un admin.
NOTE_SECTION_WEB_PUBLIC = "web_public"

# Sections volontairement absentes : gouvernance, ressources, modele_economique
# reposent surtout sur des champs internes (finances, RH).
CHAMPS_PUBLICS_DERIVES = [
    "resume", "activites", "publics", "territoire", "besoins", "partenaires",
    "competences", "projets", "enjeux", "mots_cles", "categories",
]

PROMPT_TEMPLATE = """Voici des informations PUBLIQUES sur un tiers-lieu : réponses à un questionnaire (chacune
précédée de son identifiant technique entre crochets) et/ou extraits de pages web publiques.

{reponses_texte}

Produis un JSON avec exactement ces clés :
- resume : 1-2 phrases de synthèse du lieu
- activites : synthèse des activités et services proposés
- publics : synthèse des publics accueillis
- territoire : synthèse de l'ancrage territorial
- besoins : synthèse des besoins exprimés
- partenaires : synthèse des partenariats
- competences : compétences ou savoir-faire distinctifs
- projets : projets en cours ou à venir
- enjeux : enjeux principaux identifiés
- mots_cles : liste de 5-10 mots-clés
- categories : liste (0 à {nb_categories} éléments) parmi EXACTEMENT : {categories_possibles}

Chaque synthèse textuelle fait 1 à 3 phrases. N'invente RIEN qui ne soit pas dans les réponses ci-dessus :
si une section manque d'information, mets une chaîne vide. Réponds UNIQUEMENT avec l'objet JSON.
"""


def reponses_publiques(store: Store, tiers_lieu_id: str) -> dict:
    brutes = store.get_public_answers_batch([tiers_lieu_id]).get(tiers_lieu_id, {})
    return {champ_id: v for champ_id, v in brutes.items() if champ_public(champ_id) and v not in (None, "", [])}


def notes_web_publiques(store: Store, tiers_lieu_id: str) -> list:
    """Textes des notes tirées de pages web publiques, triés (empreinte stable)."""
    return sorted(n["texte"] for n in store.get_free_text_notes(tiers_lieu_id)
                  if n.get("section_id") == NOTE_SECTION_WEB_PUBLIC and (n.get("texte") or "").strip())


def hash_reponses(reponses: dict, notes_web: list = ()) -> str:
    # Sans note web, empreinte identique à l'ancienne (réponses seules) : ajouter
    # les notes au calcul ne relance pas la synthèse des lieux qui n'en ont pas.
    contenu = {"reponses": reponses, "notes_web": list(notes_web)} if notes_web else reponses
    return hashlib.sha256(json.dumps(contenu, sort_keys=True, ensure_ascii=False, default=str)
                          .encode("utf-8")).hexdigest()


def enrichir_public(store: Store, tiers_lieu_id: str, force: bool = False,
                    client: Optional[Anthropic] = None) -> bool:
    """Renvoie True si la synthèse publique a été (re)calculée. Sans réponse
    publique ni note web publique, ou sans ligne lieu_derive, ne fait rien."""
    derive = store.get_lieu_derive(tiers_lieu_id)
    reponses = reponses_publiques(store, tiers_lieu_id)
    notes_web = notes_web_publiques(store, tiers_lieu_id)
    if derive is None or not (reponses or notes_web):
        return False
    source_hash = hash_reponses(reponses, notes_web)
    if derive.donnees_publiques and derive.donnees_publiques_source_hash == source_hash and not force:
        return False

    lignes = [f"[{cid}] {get_field(cid).label}: {valeur}" for cid, valeur in reponses.items()]
    lignes += [f"[web_{i}] {texte}" for i, texte in enumerate(notes_web)]
    prompt = PROMPT_TEMPLATE.format(
        reponses_texte="\n".join(lignes), nb_categories=len(CATEGORIES_POSSIBLES),
        categories_possibles=", ".join(CATEGORIES_POSSIBLES))
    client = client or Anthropic(timeout=90.0)
    response = client.messages.create(model=MODEL, max_tokens=2500,
                                      messages=[{"role": "user", "content": prompt}])
    log_usage(store, "enrichissement", MODEL, response.usage, tiers_lieu_id)

    texte = "".join(b.text for b in response.content if b.type == "text").strip()
    if texte.startswith("```"):
        texte = texte.split("```")[1]
        if texte.startswith("json"):
            texte = texte[4:]
    data = json.loads(texte)
    donnees = {k: data.get(k) for k in CHAMPS_PUBLICS_DERIVES}
    donnees["categories"] = [c for c in (donnees.get("categories") or []) if c in CATEGORIES_POSSIBLES]
    store.update_lieu_derive_publique(tiers_lieu_id, donnees, source_hash)
    return True


def main(force: bool = False, tous: bool = False, maximum: Optional[int] = None) -> None:
    """`maximum` plafonne les calculs réels d'un passage (tâche planifiée) ; le reste attend le suivant."""
    from dotenv import load_dotenv

    from ..api.public_data import flux_lieux
    from ..db.factory import get_admin_store
    from .enrichissement import enrich_lieu

    load_dotenv()
    store = get_admin_store()
    lieux = store.list_tiers_lieux()
    if not tous:
        publies = {p["space2_id"] for p in flux_lieux(store)}
        lieux = [lieu for lieu in lieux if lieu.id in publies]
    derives = store.get_lieu_derive_batch([lieu.id for lieu in lieux])
    faits, sans_reponse, echecs, travaux = 0, 0, 0, 0
    for lieu in lieux:
        if maximum is not None and travaux >= maximum:
            print(f"Plafond de {maximum} atteint : la suite au prochain passage.")
            break
        try:
            if lieu.id not in derives:
                travaux += 1
                # Jamais enrichi : l'enrichissement complet calcule aussi la synthèse publique.
                enrich_lieu(store, lieu.id, force=force, nom_lieu=lieu.nom)
                derive = store.get_lieu_derive(lieu.id)
                fait = bool(derive and derive.donnees_publiques)
            else:
                fait = enrichir_public(store, lieu.id, force=force)
                travaux += int(fait)
            if fait:
                faits += 1
                print(f"[ok]   {lieu.nom}")
            elif not (reponses_publiques(store, lieu.id) or notes_web_publiques(store, lieu.id)):
                sans_reponse += 1
                print(f"[vide] {lieu.nom} : aucune réponse publique ni source web, rien à présenter")
        except Exception as exc:
            echecs += 1
            travaux += 1
            print(f"[fail] {lieu.nom}: {type(exc).__name__}: {exc}")
    print(f"{faits} synthèse(s) publique(s) calculée(s) sur {len(lieux)} lieu(x) ; "
          f"{sans_reponse} sans réponse publique ; {echecs} échec(s).")


if __name__ == "__main__":
    arguments = sys.argv[1:]
    plafond = int(arguments[arguments.index("--max") + 1]) if "--max" in arguments else None
    main(force="--force" in arguments, tous="--tous" in arguments, maximum=plafond)
