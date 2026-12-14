"""Entretien de collecte mené depuis troistiers.space (le site affiche la conversation).

Même agent que l'onglet Entretien de l'app (CollecteAgent + CollecteToolHandler) : les réponses
vont dans les mêmes tables, attribuées à la personne et à son rôle dans le lieu.

Identité : chaque appel porte, en plus de la clé du site, le jeton ChangeTheGame de la personne
(en-tête X-CTG-Token), vérifié ICI auprès de ChangeTheGame (src/sso.verifier_jeton_ctg, résultat
gardé quelques minutes). La clé du site seule ne permet d'agir au nom de personne. L'email ainsi
attesté est rattaché au compte Space2 du même email (créé si besoin).

La conversation est enregistrée après chaque tour (table entretiens_site), et seule la personne
qui l'a ouverte peut la reprendre.
"""

from __future__ import annotations

import hashlib
import threading
import time
import unicodedata
from typing import Callable, Optional

from src import sso

# Mêmes libellés que l'app (src/app.py, ROLE_LABELS) : l'agent s'en sert pour personnaliser l'ouverture.
ROLE_LABELS = {
    "fondateur": "Fondateur·rice / porteur de projet",
    "equipe": "Équipe opérationnelle",
    "partenaire": "Partie prenante externe",
    "usager": "Usager régulier",
    "steward": "Steward (je continue à nourrir ce lieu)",
    "autre": "Autre",
}
ROLES = tuple(ROLE_LABELS)
MODES = ("histoire", "besoins", "campagne")
TTL_IDENTITE = 300

_identites: dict = {}
_utilisateurs: dict = {}
_verrou = threading.Lock()


class AccesRefuse(Exception):
    pass


class Introuvable(Exception):
    pass


# -- Identité -----------------------------------------------------------------

def identite(jeton: str, verifier=None) -> str:
    """Email attesté par ChangeTheGame pour ce jeton (résultat gardé TTL_IDENTITE secondes)."""
    cle = hashlib.sha256((jeton or "").encode()).hexdigest()
    with _verrou:
        trouve = _identites.get(cle)
        if trouve and trouve[1] > time.monotonic():
            return trouve[0]
    email, _ = (verifier or sso.verifier_jeton_ctg)(jeton)
    with _verrou:
        _identites[cle] = (email, time.monotonic() + TTL_IDENTITE)
    return email


def utilisateur_space2(store, email: str) -> str:
    """Identifiant du compte Space2 pour cet email (créé si besoin, email confirmé).
    Sans Supabase (développement), l'email sert d'identifiant, comme dans l'app."""
    client = getattr(store, "client", None)
    if client is None or not hasattr(client, "auth"):
        return email
    with _verrou:
        if email in _utilisateurs:
            return _utilisateurs[email]

    def lien():
        return client.auth.admin.generate_link({"type": "magiclink", "email": email})

    try:
        r = lien()
    except Exception:
        client.auth.admin.create_user({"email": email, "email_confirm": True})
        r = lien()
    uid = str(r.user.id)
    with _verrou:
        _utilisateurs[email] = uid
    return uid


# -- Conversations --------------------------------------------------------------

class ConversationsSupabase:
    def __init__(self, client):
        self.client = client

    def creer(self, ligne: dict) -> dict:
        return self.client.table("entretiens_site").insert(ligne).execute().data[0]

    def lire(self, conv_id: str) -> Optional[dict]:
        r = self.client.table("entretiens_site").select("*").eq("id", conv_id).limit(1).execute()
        return (r.data or [None])[0]

    def maj(self, conv_id: str, champs: dict) -> None:
        from datetime import datetime, timezone
        champs = {**champs, "maj_le": datetime.now(timezone.utc).isoformat()}
        self.client.table("entretiens_site").update(champs).eq("id", conv_id).execute()

    def lister(self, user_id: str) -> list:
        r = (self.client.table("entretiens_site").select("id, tiers_lieu_id, role, mode, campagne_id, maj_le")
             .eq("user_id", user_id).order("maj_le", desc=True).limit(20).execute())
        return r.data or []


class ConversationsMemoire:
    def __init__(self):
        self.lignes: dict = {}
        self.n = 0

    def creer(self, ligne: dict) -> dict:
        self.n += 1
        ligne = {"id": f"conv-{self.n}", "maj_le": f"{self.n:06d}", **ligne}
        self.lignes[ligne["id"]] = ligne
        return dict(ligne)

    def lire(self, conv_id: str) -> Optional[dict]:
        l = self.lignes.get(conv_id)
        return dict(l) if l else None

    def maj(self, conv_id: str, champs: dict) -> None:
        self.n += 1
        self.lignes[conv_id].update(champs, maj_le=f"{self.n:06d}")

    def lister(self, user_id: str) -> list:
        return sorted((dict(l) for l in self.lignes.values() if l["user_id"] == user_id),
                      key=lambda l: l["maj_le"], reverse=True)


_conversations_dev = ConversationsMemoire()


def conversations_du_store(store):
    client = getattr(store, "client", None)
    return ConversationsSupabase(client) if client is not None and hasattr(client, "table") else _conversations_dev


# -- Lieux ----------------------------------------------------------------------

def _norm(t: str) -> str:
    return unicodedata.normalize("NFD", t or "").encode("ascii", "ignore").decode().lower().strip()


_cache_lieux: dict = {}


def chercher_lieux(store, q: str, limite: int = 20) -> list:
    """Lieux dont le nom contient `q` (sans accents ni casse) — pour choisir son lieu."""
    q = _norm(q)
    if len(q) < 2:
        return []
    with _verrou:
        cache = _cache_lieux.get("v")
        if not cache or cache[1] < time.monotonic():
            cache = (store.list_tiers_lieux(), time.monotonic() + 300)
            _cache_lieux["v"] = cache
    trouves = [l for l in cache[0] if q in _norm(l.nom)]
    trouves.sort(key=lambda l: (not _norm(l.nom).startswith(q), l.nom.lower()))
    return [{"id": l.id, "nom": l.nom, "commune": getattr(l, "commune", None), "region": l.region, "pays": l.pays}
            for l in trouves[:limite]]


def _lieu_par_id(store, lieu_id: str):
    with _verrou:
        cache = _cache_lieux.get("v")
    lieux = cache[0] if cache else store.list_tiers_lieux()
    lieu = next((l for l in lieux if l.id == lieu_id), None)
    if lieu is None:
        lieu = next((l for l in store.list_tiers_lieux() if l.id == lieu_id), None)
    return lieu


# -- Agent ----------------------------------------------------------------------

def _agent_par_defaut(store, conv: dict, user_id: str):
    from src.agent.collecte_agent import CollecteAgent
    from src.agent.collecte_tools import CollecteToolHandler
    from src.questionnaire.schema import Role
    session = store.get_or_start_session(conv["tiers_lieu_id"], conv["contributeur_id"])
    handler = CollecteToolHandler(store, conv["tiers_lieu_id"], conv["contributeur_id"], session, Role(conv["role"]),
                                  mode_entretien=conv["mode"], campagne_id=conv.get("campagne_id"))
    agent = CollecteAgent(handler, store=store, tiers_lieu_id=conv["tiers_lieu_id"], user_id=user_id)
    agent.messages = list(conv.get("messages") or [])
    return agent


def _completion(agent) -> Optional[dict]:
    try:
        return agent.tool_handler.campagne_completion()
    except Exception:
        return None


def choix_rapide(agent) -> Optional[dict]:
    """La prochaine question à choix de la section en cours (oui/non, choix unique, choix multiple,
    échelle 1-5), comme le panneau « Réponse rapide » de l'app — ou None s'il n'y en a pas."""
    from src.agent.collecte_tools import champs_choix_rapide
    try:
        champs = champs_choix_rapide(agent.tool_handler.execute("get_current_section", {}))
    except Exception:
        return None
    if not champs:
        return None
    f = champs[0]
    return {"champ_id": f["id"], "label": f["label"], "type": f["type"],
            "options": list(f.get("options") or []), "max_choices": f.get("max_choices")}


def _vue(conv: dict, nom_lieu: Optional[str] = None, completion: Optional[dict] = None,
         choix: Optional[dict] = None) -> dict:
    return {"id": conv["id"], "tiers_lieu_id": conv["tiers_lieu_id"], "nom_lieu": nom_lieu, "role": conv["role"],
            "mode": conv["mode"], "campagne_id": conv.get("campagne_id"),
            "historique": conv.get("historique") or [], "completion": completion, "choix_rapide": choix}


def ouvrir(store, email: str, user_id: str, *, lieu_id: Optional[str] = None, nouveau_lieu: Optional[str] = None,
           role: str, mode: str = "histoire", campagne: Optional[str] = None,
           fabrique_agent: Callable = _agent_par_defaut) -> dict:
    """Ouvre un entretien pour un lieu existant (lieu_id) ou nouveau (nouveau_lieu = son nom)."""
    from src.agent.collecte_agent import opening_message
    from src.questionnaire.resolver import campagne_completion_stats

    if role not in ROLES:
        raise ValueError("rôle inconnu")
    if mode not in MODES:
        raise ValueError("mode inconnu")
    if lieu_id:
        lieu = _lieu_par_id(store, lieu_id)
        if lieu is None:
            raise Introuvable("lieu")
    elif nouveau_lieu and 2 <= len(nouveau_lieu.strip()) <= 200:
        lieu = store.get_or_create_tiers_lieu(user_id, nouveau_lieu.strip())
        with _verrou:
            _cache_lieux.pop("v", None)
    else:
        raise ValueError("lieu manquant")

    campagne_choisie = None
    if mode == "campagne":
        actives = store.get_active_campagnes_prioritaires()
        campagne_choisie = next((c for c in actives if campagne in (c.code, c.id)), None) if campagne else None
        if campagne_choisie is None:
            raise Introuvable("campagne")

    contributeur = store.get_or_create_contributeur(user_id, lieu.id, role)
    if getattr(contributeur, "bloque", False):
        raise AccesRefuse("contributeur bloqué")
    reponses = store.get_answers(lieu.id, contributeur.id)
    if reponses.get("nom_lieu") is None:
        store.save_answer(lieu.id, contributeur.id, "nom_lieu", lieu.nom)

    depot = conversations_du_store(store)
    conv = depot.creer({
        "user_id": user_id, "email": email, "tiers_lieu_id": lieu.id, "contributeur_id": contributeur.id,
        "role": role, "mode": mode, "campagne_id": campagne_choisie.id if campagne_choisie else None,
        "messages": [], "historique": [],
    })
    agent = fabrique_agent(store, conv, user_id)
    ouverture = agent.send(opening_message(
        store, lieu.id, nom_lieu=lieu.nom, contributeur_id=contributeur.id, role_label=ROLE_LABELS[role],
        mode_entretien=mode,
        campagne_titre=campagne_choisie.titre if campagne_choisie else None,
        campagne_progression=(campagne_completion_stats(reponses, campagne_choisie.champ_ids)
                              if campagne_choisie else None),
    ))
    historique = [{"role": "assistant", "texte": ouverture}]
    depot.maj(conv["id"], {"messages": agent.messages, "historique": historique})
    conv.update(messages=agent.messages, historique=historique)
    return _vue(conv, lieu.nom, _completion(agent), choix_rapide(agent))


def _conversation_a_soi(store, user_id: str, conv_id: str) -> dict:
    conv = conversations_du_store(store).lire(conv_id)
    if not conv or conv["user_id"] != user_id:
        raise Introuvable("conversation")
    return conv


def lire(store, user_id: str, conv_id: str, fabrique_agent: Callable = _agent_par_defaut) -> dict:
    conv = _conversation_a_soi(store, user_id, conv_id)
    lieu = _lieu_par_id(store, conv["tiers_lieu_id"])
    agent = fabrique_agent(store, conv, user_id)  # sans appel à Claude : seulement pour la question à choix
    return _vue(conv, lieu.nom if lieu else None, _completion(agent), choix_rapide(agent))


def _reponses(store, conv: dict, apres_besoins: Optional[Callable]) -> Optional[dict]:
    """Réponses du lieu avant le tour, seulement si quelqu'un veut comparer (besoins vers ChangeTheGame)."""
    if apres_besoins is None:
        return None
    try:
        return dict(store.get_answers(conv["tiers_lieu_id"]) or {})
    except Exception:
        return None


def repondre(store, user_id: str, conv_id: str, texte: str, fabrique_agent: Callable = _agent_par_defaut,
             apres_besoins: Optional[Callable] = None) -> dict:
    """apres_besoins(lieu, reponses_avant) : appelé après le tour (src/besoins_ctg.apres_tour)."""
    texte = (texte or "").strip()
    if not texte or len(texte) > 4000:
        raise ValueError("message vide ou trop long")
    conv = _conversation_a_soi(store, user_id, conv_id)
    avant_reponses = _reponses(store, conv, apres_besoins)
    agent = fabrique_agent(store, conv, user_id)
    avant = _completion(agent)
    reponse = agent.send(texte)
    historique = list(conv.get("historique") or []) + [{"role": "user", "texte": texte},
                                                      {"role": "assistant", "texte": reponse}]
    conversations_du_store(store).maj(conv_id, {"messages": agent.messages, "historique": historique})
    conv.update(historique=historique)
    lieu = _lieu_par_id(store, conv["tiers_lieu_id"])
    apres = _completion(agent)
    _notifier_mi_chemin(store, conv, avant, apres, lieu.nom if lieu else None)
    if apres_besoins is not None and avant_reponses is not None:
        apres_besoins(lieu, avant_reponses)
    return _vue(conv, lieu.nom if lieu else None, apres, choix_rapide(agent))


def _notifier_mi_chemin(store, conv: dict, avant: Optional[dict], apres: Optional[dict], nom_lieu: Optional[str]) -> None:
    """Comme l'app (_maj_completion) : un e-mail à l'équipe quand une campagne franchit 50 % PENDANT ce tour.
    Jamais d'erreur remontée : la notification ne doit pas faire échouer la réponse."""
    try:
        if not conv.get("campagne_id") or not apres or apres.get("pourcentage", 0) < 50:
            return
        if avant and avant.get("pourcentage", 0) >= 50:
            return
        from src.notifications import notifier_mi_chemin_campagne
        from src.questionnaire.schema import get_field
        campagne = next((c for c in store.get_active_campagnes_prioritaires() if c.id == conv["campagne_id"]), None)
        if campagne is None:
            return
        answers = store.get_answers(conv["tiers_lieu_id"], conv["contributeur_id"])
        reponses = []
        for champ_id in campagne.champ_ids or []:
            valeur = answers.get(champ_id)
            if valeur in (None, "") or champ_id.startswith("libre::"):
                continue
            champ = get_field(champ_id)
            reponses.append((champ.label if champ else champ_id, valeur))
        notifier_mi_chemin_campagne(nom_lieu=nom_lieu or "?", role_label=ROLE_LABELS.get(conv["role"], conv["role"]),
                                    campagne_titre=campagne.titre, pourcentage=apres["pourcentage"], reponses=reponses)
    except Exception:
        import logging
        logging.getLogger("space2.entretien").exception("Notification de mi-parcours impossible")


def lister(store, user_id: str) -> list:
    sortie = []
    for c in conversations_du_store(store).lister(user_id):
        lieu = _lieu_par_id(store, c["tiers_lieu_id"])
        sortie.append({"id": c["id"], "nom_lieu": lieu.nom if lieu else None, "role": c["role"], "mode": c["mode"],
                       "campagne_id": c.get("campagne_id"), "maj_le": c.get("maj_le")})
    return sortie


def _valeur_valide(champ: dict, valeur):
    """La valeur proposée, si elle correspond au type et aux options de la question ; sinon ValueError."""
    t, options = champ["type"], champ.get("options") or []
    if t == "boolean" and isinstance(valeur, bool):
        return valeur
    if t == "single_choice" and isinstance(valeur, str) and valeur in options:
        return valeur
    if t == "multi_choice" and isinstance(valeur, list) and valeur and all(isinstance(v, str) and v in options for v in valeur):
        valeur = list(dict.fromkeys(valeur))
        if champ.get("max_choices") and len(valeur) > champ["max_choices"]:
            raise ValueError("trop de choix")
        return valeur
    if t == "scale_1_5" and isinstance(valeur, int) and not isinstance(valeur, bool) and 1 <= valeur <= 5:
        return valeur
    raise ValueError("réponse invalide pour cette question")


def repondre_choix(store, user_id: str, conv_id: str, champ_id: str, valeur,
                   fabrique_agent: Callable = _agent_par_defaut, apres_besoins: Optional[Callable] = None) -> dict:
    """Réponse rapide (cases, boutons) à LA question à choix en attente — et à aucune autre :
    enregistrée directement, puis l'agent est prévenu pour réagir et enchaîner, exactement comme
    le panneau « Réponse rapide » de l'app (la règle de son prompt évite qu'il la réenregistre)."""
    conv = _conversation_a_soi(store, user_id, conv_id)
    avant_reponses = _reponses(store, conv, apres_besoins)
    agent = fabrique_agent(store, conv, user_id)
    attendu = choix_rapide(agent)
    if not attendu or attendu["champ_id"] != champ_id:
        raise ValueError("cette question n'est plus en attente")
    valeur = _valeur_valide(attendu, valeur)
    avant = _completion(agent)
    agent.tool_handler.execute("save_answer", {"champ_id": champ_id, "valeur": valeur})
    if isinstance(valeur, list):
        affiche = ", ".join(valeur)
    elif isinstance(valeur, bool):
        affiche = "Oui" if valeur else "Non"
    else:
        affiche = str(valeur)
    reponse = agent.send(f"[Réponse via sélection rapide — déjà enregistrée] {attendu['label']} : {affiche}")
    historique = list(conv.get("historique") or []) + [{"role": "user", "texte": f"{attendu['label']} : {affiche}"},
                                                      {"role": "assistant", "texte": reponse}]
    conversations_du_store(store).maj(conv_id, {"messages": agent.messages, "historique": historique})
    conv.update(historique=historique)
    lieu = _lieu_par_id(store, conv["tiers_lieu_id"])
    apres = _completion(agent)
    _notifier_mi_chemin(store, conv, avant, apres, lieu.nom if lieu else None)
    if apres_besoins is not None and avant_reponses is not None:
        apres_besoins(lieu, avant_reponses)
    return _vue(conv, lieu.nom if lieu else None, apres, choix_rapide(agent))


# -- Enquêtes (campagnes) proposées à l'ouverture -------------------------------------

def _contexte_court(campagne) -> str:
    """Comme l'app (_contexte_court_campagne) : première phrase de la description, puis la date de fin."""
    import re
    description = (campagne.description or "").strip()
    phrase = re.split(r"(?<=[.!?])\s|\n", description, maxsplit=1)[0].strip() if description else ""
    if len(phrase) > 160:
        phrase = phrase[:157].rsplit(" ", 1)[0] + "…"
    return phrase


def campagnes(store, lieu_id: Optional[str] = None) -> list:
    """Enquêtes actives, et pour un lieu donné : déjà entamée ACTIVEMENT par ce lieu (au moins une réponse
    marquée de cette campagne, comme _campagne_en_cours_pour_lieu de l'app) et sa progression."""
    from src.questionnaire.resolver import campagne_completion_stats
    actives = store.get_active_campagnes_prioritaires()
    entamees, reponses = set(), {}
    if lieu_id and _lieu_par_id(store, lieu_id) is not None:
        entamees = store.get_campagne_ids_entames(lieu_id) or set()
        if entamees:
            reponses = store.get_answers(lieu_id)
    sortie = []
    for c in actives:
        stats = campagne_completion_stats(reponses, c.champ_ids) if c.id in entamees else None
        sortie.append({"code": c.code or c.id, "titre": c.titre, "contexte": _contexte_court(c),
                       "date_fin": str(c.date_fin)[:10] if c.date_fin else None,
                       "entamee": bool(stats and stats.get("repondus", 0) > 0), "progression": stats})
    return sortie


# -- Sources transmises pendant l'entretien (document, lien, texte collé) -------------
# Même pipeline que le panneau « Transmettre une source » de l'app (_transmettre_source_entretien) :
# le texte est extrait (rien n'est conservé, ni le fichier ni son texte brut), résumé par un appel léger
# (web_crawl.extraire_essentiel), puis remis à l'agent comme un tour de conversation ; l'agent range
# lui-même ce qui est utile (save_answer, notes). Limites : 20 Mo par document, PDF / docx / txt / md, signature du
# fichier vérifiée, archive docx plafonnée, liens vers des sites publics seulement, 10 sources par
# personne et par jour.

MAX_SOURCES_PAR_JOUR = 10
MAX_TEXTE_COLLE = 50_000
MAX_DOCX_DECOMPRESSE = 60 * 1024 * 1024
_sources_du_jour: dict = {}


def _compter_source(user_id: str, maintenant: Optional[float] = None) -> None:
    maintenant = time.time() if maintenant is None else maintenant
    with _verrou:
        recents = [t for t in _sources_du_jour.get(user_id, []) if maintenant - t < 86_400]
        if len(recents) >= MAX_SOURCES_PAR_JOUR:
            _sources_du_jour[user_id] = recents
            raise ValueError(f"limite atteinte : {MAX_SOURCES_PAR_JOUR} sources par jour")
        recents.append(maintenant)
        _sources_du_jour[user_id] = recents


def _verifier_octets(octets: bytes, suffixe: str) -> None:
    import io
    import zipfile
    if suffixe == ".pdf" and not octets.startswith(b"%PDF"):
        raise ValueError("ce fichier n'est pas un PDF")
    if suffixe == ".docx":
        if not octets.startswith(b"PK\x03\x04"):
            raise ValueError("ce fichier n'est pas un document Word (docx)")
        try:
            with zipfile.ZipFile(io.BytesIO(octets)) as z:
                if sum(i.file_size for i in z.infolist()) > MAX_DOCX_DECOMPRESSE:
                    raise ValueError("document trop volumineux une fois ouvert")
        except zipfile.BadZipFile:
            raise ValueError("document Word illisible")
    if suffixe in (".txt", ".md") and b"\x00" in octets[:4096]:
        raise ValueError("ce fichier n'est pas un texte")


def texte_de_la_source(*, nature: str, fichier_nom: Optional[str] = None, fichier_base64: Optional[str] = None,
                       url: Optional[str] = None, texte: Optional[str] = None, session=None) -> tuple:
    """(texte brut, libellé de la source pour l'agent, libellé affiché dans la conversation)."""
    import base64
    from src.api import bibliotheque_api as bib
    if nature == "document":
        nom = " ".join((fichier_nom or "").split())[:200]
        suffixe = ("." + nom.rsplit(".", 1)[-1].lower()) if "." in nom else ""
        if suffixe not in bib.SUFFIXES_DOCUMENTS:
            raise ValueError("format accepté : PDF, docx, txt ou md")
        try:
            octets = base64.b64decode(fichier_base64 or "", validate=True)
        except Exception:
            raise ValueError("fichier illisible")
        if not octets:
            raise ValueError("fichier vide")
        if len(octets) > bib.MAX_DOCUMENT:
            raise ValueError("document trop lourd (20 Mo au plus)")
        _verifier_octets(octets, suffixe)
        return bib._texte_document(octets, suffixe), f"le document déposé « {nom} »", f"📎 Document transmis : {nom}"
    if nature == "lien":
        adresse = (url or "").strip()[:2000]
        if not adresse:
            raise ValueError("lien manquant")
        import requests
        try:
            brut = bib.texte_du_lien(adresse, session)
        except requests.RequestException:
            raise ValueError("ce lien n'a pas pu être lu (site injoignable ou page introuvable)")
        return brut, f"le lien {adresse}", f"🔗 Lien transmis : {adresse}"
    if nature == "texte":
        contenu = (texte or "").strip()
        if not contenu:
            raise ValueError("texte vide")
        return contenu[:MAX_TEXTE_COLLE], "un texte collé par le répondant", "📋 Texte transmis"
    raise ValueError("nature inconnue : document, lien ou texte")


def transmettre_source(store, user_id: str, conv_id: str, *, nature: str, fichier_nom: Optional[str] = None,
                       fichier_base64: Optional[str] = None, url: Optional[str] = None, texte: Optional[str] = None,
                       fabrique_agent: Callable = _agent_par_defaut, extraire: Optional[Callable] = None,
                       session=None) -> dict:
    conv = _conversation_a_soi(store, user_id, conv_id)
    _compter_source(user_id)
    brut, source_label, label_affiche = texte_de_la_source(
        nature=nature, fichier_nom=fichier_nom, fichier_base64=fichier_base64, url=url, texte=texte, session=session)
    lieu = _lieu_par_id(store, conv["tiers_lieu_id"])
    nom_lieu = lieu.nom if lieu else "?"
    if not (brut or "").strip():
        raise ValueError("aucun texte lisible dans cette source (un PDF scanné n'est pas lu)")
    if extraire is None:
        from src.agent.web_crawl import extraire_essentiel as extraire
    resume = extraire(store, conv["tiers_lieu_id"], nom_lieu, brut, source_label)
    agent = fabrique_agent(store, conv, user_id)
    if not resume:
        vue = _vue(conv, nom_lieu, _completion(agent), choix_rapide(agent))
        vue["apport"] = None
        return vue
    avant = _completion(agent)
    reponse = agent.send(f"[Document transmis par le répondant — {source_label}]\n\n{resume}")
    historique = list(conv.get("historique") or []) + [{"role": "user", "texte": label_affiche},
                                                      {"role": "assistant", "texte": reponse}]
    conversations_du_store(store).maj(conv_id, {"messages": agent.messages, "historique": historique})
    conv.update(historique=historique)
    apres = _completion(agent)
    _notifier_mi_chemin(store, conv, avant, apres, nom_lieu)
    vue = _vue(conv, nom_lieu, apres, choix_rapide(agent))
    vue["apport"] = {"label": label_affiche, "resume": resume}
    return vue
