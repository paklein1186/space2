"""Recalcul de la synthèse PUBLIQUE dès qu'une réponse change (décision de PA du 13/12/2026).

La synthèse publique est la seule présentation d'un lieu envoyée à Changethegame. Elle n'était refaite que la
nuit (tâche `space2-syntheses-publiques`, 50 lieux au plus) ou à l'ouverture de la fiche : un lieu rempli en
journée restait sans description chez ctg jusqu'au lendemain, voire plus.

Chaque écriture qui peut changer ce qui est public (réponse de l'entretien, correction d'un admin, réponse
supprimée, note web publique, contributeur bloqué ou débloqué) appelle `planifier_synthese_publique`. Le calcul
part après un court délai sans nouvelle écriture sur le même lieu : un entretien enregistre ses réponses une à
une, et un appel au modèle par réponse coûterait cher pour rien. L'empreinte des réponses publiques évite tout
appel quand rien de public n'a changé. Changethegame relit le flux toutes les 30 minutes.

Le minuteur vit dans le processus (API ou application) : si celui-ci s'arrête avant, la tâche nocturne rattrape.
"""

from __future__ import annotations

import logging
import os
import threading
from typing import Callable, Optional

logger = logging.getLogger(__name__)

DELAI_PAR_DEFAUT = 90.0

_minuteurs: dict = {}
_verrou = threading.Lock()


def delai_secondes() -> float:
    try:
        return max(0.0, float(os.environ.get("SYNTHESE_PUBLIQUE_DELAI", DELAI_PAR_DEFAUT)))
    except ValueError:
        return DELAI_PAR_DEFAUT


def recalculer_synthese_publique(store, tiers_lieu_id: str, nom_lieu: str = "", client=None) -> bool:
    """Même règle que la tâche nocturne : un lieu jamais enrichi passe par l'enrichissement complet (qui calcule
    aussi la synthèse publique), les autres par la seule synthèse publique. Renvoie True si elle a été calculée."""
    from .enrichissement_public import enrichir_public

    if store.get_lieu_derive(tiers_lieu_id) is None:
        from .enrichissement import enrich_lieu
        enrich_lieu(store, tiers_lieu_id, nom_lieu=nom_lieu)
        derive = store.get_lieu_derive(tiers_lieu_id)
        return bool(derive and derive.donnees_publiques)
    return enrichir_public(store, tiers_lieu_id, client=client)


def _store_admin():
    from ..db.factory import get_admin_store
    return get_admin_store()


def planifier_synthese_publique(tiers_lieu_id: Optional[str], nom_lieu: str = "", delai: Optional[float] = None,
                                store_factory: Callable = _store_admin) -> bool:
    """Programme le recalcul de la synthèse publique d'un lieu ; une nouvelle écriture sur le même lieu repousse le
    délai. N'échoue jamais : l'écriture qui l'appelle doit toujours aboutir. Renvoie True si un calcul est prévu."""
    if not tiers_lieu_id:
        return False
    if not os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("SYNTHESE_PUBLIQUE_IMMEDIATE") == "0":
        return False  # pas de modèle disponible (tests, poste local) : la tâche nocturne s'en chargera
    attente = delai_secondes() if delai is None else delai

    def lancer():
        with _verrou:
            if _minuteurs.get(tiers_lieu_id) is minuteur:
                _minuteurs.pop(tiers_lieu_id, None)
        try:
            fait = recalculer_synthese_publique(store_factory(), tiers_lieu_id, nom_lieu)
            logger.info("Synthèse publique %s pour le lieu %s", "recalculée" if fait else "inchangée", tiers_lieu_id)
        except Exception:
            logger.exception("Synthèse publique immédiate impossible pour le lieu %s (la tâche nocturne réessaiera)",
                             tiers_lieu_id)

    try:
        with _verrou:
            ancien = _minuteurs.pop(tiers_lieu_id, None)
            if ancien is not None:
                ancien.cancel()
            minuteur = threading.Timer(attente, lancer)
            minuteur.daemon = True
            _minuteurs[tiers_lieu_id] = minuteur
            minuteur.start()
        return True
    except Exception:
        logger.exception("Impossible de programmer la synthèse publique du lieu %s", tiers_lieu_id)
        return False


def en_attente() -> list:
    """Lieux dont un recalcul est programmé (diagnostic et tests)."""
    with _verrou:
        return list(_minuteurs)
