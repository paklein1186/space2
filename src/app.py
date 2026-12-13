"""Interface Streamlit : entretien de collecte, annuaire/cartographie, et
(à venir) assistant RAG. Authentification par email sans mot de passe —
via Supabase OTP si `SUPABASE_URL`/`SUPABASE_KEY` sont configurés, sinon un
mode développement local (identification simple, sans vérification) pour
travailler sans compte Supabase.
"""

from __future__ import annotations

import html
import logging
import math
import io
import os
import time
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd
import folium
from folium.plugins import MarkerCluster
from streamlit_folium import st_folium
import streamlit as st
import streamlit.components.v1 as components
from dotenv import load_dotenv

from src.agent.synthese_differee import planifier_synthese_publique
from src.agent.collecte_agent import CollecteAgent, opening_message
from src.agent.collecte_tools import (
    CODA_CLOTURE_CAMPAGNE,
    MESSAGE_CLOTURE_GENERIQUE,
    CollecteToolHandler,
    champs_choix_rapide,
    texte_intro_campagne,
)
from src.annuaire import (
    besoins_chips_html,
    build_fiche_lieu,
    category_chips_html,
    default_visual,
    field_label,
    lieux_avec_coordonnees,
    photo_html,
    render_fiche_header,
    render_fiche_sections,
    vignette_html,
)
from src.auth_session import clear_session_cookie, read_session_cookie, save_session_cookie
from src.db.factory import get_admin_store, get_store
from src.db.store import Litige
from src.donnees_observatoire import (donnees_annuaire, invalider_annuaire, prechargement_annuaire,
                                      prechargement_observatoire)
from src.i18n import language_toggle, t, t_categorie
from src.recherche_lieux import lieu_au_nom_exact, rechercher_lieux
from src.questionnaire.resolver import campagne_completion_stats, completion_stats, country_code_for
from src.questionnaire.schema import MODULES_CAMPAGNES, QUESTIONNAIRE, CATEGORIES_POSSIBLES, FieldType, Role, all_fields, get_field
from src.theme import apply_theme
from src.voice_input import bouton_dictee, consume_voice_transcript

ROLES_INTERNES = {"fondateur", "equipe", "steward"}

# Chronométrage diagnostic de l'Annuaire (données/carte/grille) — même
# principe que src/agent/rag_agent.py (_log) : localiser où passe le temps
# sur un chargement lent plutôt que de deviner. logging.INFO, visible dans
# les logs Streamlit Cloud (Manage app → Logs).
_log = logging.getLogger("space2.app")
if not _log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    _log.addHandler(_handler)
_log.setLevel(logging.INFO)
_log.propagate = False

RAG_DISPONIBLE = bool(os.environ.get("VOYAGE_API_KEY"))
# Pas d'API stable pour lire l'URL publique depuis le serveur Streamlit —
# configurable via env var (déploiements alternatifs), avec l'URL de
# production actuelle en repli.
URL_BASE_APP = os.environ.get("URL_BASE_APP", "https://space2.streamlit.app")

load_dotenv()
st.set_page_config(page_title="Lieux hybrides et territoires", layout="wide")
apply_theme()
language_toggle()
prechargement_observatoire()
prechargement_annuaire()

# Contournement d'authentification STRICTEMENT réservé au développement local.
# ⚠️ Ne JAMAIS définir LOCAL_DEV_AUTOLOGIN dans les secrets Streamlit Cloud (ou
# tout environnement accessible publiquement) — quiconque ouvrirait l'app
# aurait alors un accès admin complet sans vérification d'email.
LOCAL_DEV_AUTOLOGIN = os.environ.get("LOCAL_DEV_AUTOLOGIN", "").lower() in ("1", "true", "yes")
LOCAL_DEV_ADMIN_EMAIL = os.environ.get("LOCAL_DEV_ADMIN_EMAIL", "admin@localhost")

SUPABASE_CONFIGURED = bool(os.environ.get("SUPABASE_URL") and os.environ.get("SUPABASE_KEY"))


def _supabase_client():
    """Un seul client Supabase par session Streamlit, réutilisé à chaque
    rerun — indispensable pour que la session posée par verify_otp() reste
    active (un client recréé à chaque rerun repartirait anonyme, et les
    policies RLS `auth.role() = 'authenticated'` rejetteraient tout)."""
    if "supabase_client" not in st.session_state:
        # creer_client (HTTP/1.1) et pas create_client (HTTP/2 par défaut) :
        # ce client sert à toutes les lectures d'un utilisateur connecté, y
        # compris les outils de la Bibliothèque exécutés en parallèle — en
        # HTTP/2, ces lectures concurrentes échouaient (RemoteProtocolError,
        # « 400 Bad Request » HTML), et l'assistant répondait « problème
        # technique », voire qu'il n'y avait aucun lieu en Belgique.
        from src.db.supabase_store import creer_client
        st.session_state["supabase_client"] = creer_client(
            os.environ["SUPABASE_URL"], os.environ["SUPABASE_KEY"]
        )
    return st.session_state["supabase_client"]


def _connexion_par_ticket(ticket: str) -> bool:
    """Connexion unique depuis troistiers.space (voir src/sso.py) : le ticket, délivré par
    l'API après vérification du jeton ChangeTheGame, est échangé UNE fois contre une session
    Space2 pour le même email — sans code par e-mail. Le ticket est retiré de l'adresse dans
    tous les cas. En cas d'échec (expiré, déjà utilisé), on retombe sur l'écran habituel."""
    st.query_params.pop("ticket", None)
    if not SUPABASE_CONFIGURED:
        return False
    try:
        from src import sso
        admin = get_admin_store()
        email = sso.consommer_ticket(sso.tickets_du_store(admin), ticket)
        if not email:
            st.info(t("auth.ticket_expire"))
            return False
        result = sso.ouvrir_session_space2(admin.client, _supabase_client(), email)
    except Exception as exc:  # jamais bloquant : l'écran de connexion reste disponible
        import logging
        logging.getLogger("space2.sso").exception("Connexion par ticket impossible")
        st.warning(f"{t('auth.ticket_erreur')} ({type(exc).__name__}: {exc})")
        return False
    if not getattr(result, "user", None):
        return False
    st.session_state["user_id"] = result.user.id
    st.session_state["user_email"] = result.user.email
    if getattr(result, "session", None) and result.session.refresh_token:
        save_session_cookie(result.session.refresh_token)
    from src.notifications import notifier_connexion
    notifier_connexion(result.user.email)
    return True


def auth_screen() -> str | None:
    """Renvoie l'identifiant utilisateur une fois authentifié, sinon None
    (et affiche l'écran de connexion)."""
    if "user_id" in st.session_state:
        return st.session_state["user_id"]

    if st.query_params.get("ticket"):
        if _connexion_par_ticket(st.query_params.get("ticket")):
            st.rerun()

    if LOCAL_DEV_AUTOLOGIN:
        # Connexion admin immédiate, sans passer par Supabase Auth — utilise
        # get_admin_store() (clé service_role, contourne RLS) plutôt qu'un
        # client anonyme qui serait de toute façon rejeté par les policies.
        st.session_state["user_id"] = LOCAL_DEV_ADMIN_EMAIL
        st.session_state["user_email"] = LOCAL_DEV_ADMIN_EMAIL
        st.session_state["use_admin_store"] = True
        return st.session_state["user_id"]

    if not SUPABASE_CONFIGURED:
        # Mode dev sans Supabase : pas de vraie sécurité de toute façon, donc
        # un cookie suffit à éviter de retaper son email à chaque visite.
        saved_email = read_session_cookie()
        if saved_email and "dev_cookie_declined" not in st.session_state:
            st.session_state["user_id"] = saved_email
            st.rerun()

        st.title(t("auth.title"))
        st.info(
            "Mode développement local : aucun projet Supabase configuré "
            "(`SUPABASE_URL`/`SUPABASE_KEY` absents de `.env`). L'identification "
            "ci-dessous n'est pas vérifiée — pratique pour tester, à remplacer "
            "par le vrai flux Supabase en production."
        )
        with st.form("dev_login_form"):
            email = st.text_input(t("auth.email_label"))
            submitted = st.form_submit_button("Continuer")
        if submitted and email:
            st.session_state["user_id"] = email
            st.session_state["user_email"] = email
            save_session_cookie(email)
            st.rerun()
        return None

    client = _supabase_client()

    # Restaure une session déjà ouverte (cookie posé lors d'une connexion
    # précédente) avant d'afficher le moindre formulaire — évite de redemander
    # un email à chaque visite. `cookie_restore_failed` empêche de reboucler
    # indéfiniment si le refresh_token est expiré ou invalide. `just_logged_out`
    # (posé par le bouton "Se déconnecter", consommé une seule fois ici) évite
    # une reconnexion automatique juste après : le composant cookie répond de
    # façon asynchrone, et un rerun immédiat après la suppression peut encore
    # relire l'ancien refresh_token avant que le navigateur n'ait fini de le
    # supprimer — constaté en production (déconnexion suivie d'une reconnexion
    # automatique silencieuse).
    just_logged_out = st.session_state.pop("just_logged_out", False)
    if not just_logged_out and "otp_sent_to" not in st.session_state and "cookie_restore_failed" not in st.session_state:
        refresh_token = read_session_cookie()
        if refresh_token:
            try:
                result = client.auth.refresh_session(refresh_token)
            except Exception:
                result = None
            if result and result.user:
                st.session_state["user_id"] = result.user.id
                st.session_state["user_email"] = result.user.email
                if result.session and result.session.refresh_token:
                    save_session_cookie(result.session.refresh_token)
                st.rerun()
            else:
                st.session_state["cookie_restore_failed"] = True
        elif "cookie_probe_fait" not in st.session_state:
            # Le composant cookie renvoie {} au tout premier affichage (il
            # répond au rerun suivant) : sans ce second passage, une session
            # déjà ouverte était envoyée au formulaire de connexion à chaque
            # nouvel onglet ou relance du navigateur.
            st.session_state["cookie_probe_fait"] = True
            time.sleep(0.6)
            st.rerun()

    st.title(t("auth.title"))

    if "otp_sent_to" not in st.session_state:
        with st.form("otp_request_form"):
            email = st.text_input(t("auth.email_label"))
            submitted = st.form_submit_button(t("auth.send_code"))
        if submitted and email:
            try:
                client.auth.sign_in_with_otp({"email": email})
                st.session_state["otp_sent_to"] = email
                st.rerun()
            except Exception as exc:
                message = str(exc)
                if "security purposes" in message or "rate limit" in message.lower():
                    st.warning(
                        "Une demande a déjà été envoyée récemment pour cet email — "
                        "Supabase impose un délai anti-spam d'environ 60 secondes entre "
                        "deux demandes. Patientez une minute sans recliquer, puis réessayez "
                        "une seule fois."
                    )
                else:
                    st.error(f"Échec de l'envoi du code de connexion : {message}")
        return None

    st.write(t("auth.code_sent", email=st.session_state["otp_sent_to"]))
    with st.form("otp_verify_form"):
        code = st.text_input(t("auth.code_label"))
        col1, col2 = st.columns(2)
        with col1:
            verify = st.form_submit_button(t("auth.verify"))
        with col2:
            change_email = st.form_submit_button(t("auth.change_email"))
    if change_email:
        st.session_state.pop("otp_sent_to", None)
        st.rerun()
    if verify and code:
        try:
            result = client.auth.verify_otp({
                "email": st.session_state["otp_sent_to"], "token": code.strip(), "type": "email",
            })
        except Exception as exc:
            st.error(f"Code invalide ou expiré : {exc}")
            return None
        if result.user:
            st.session_state.pop("otp_sent_to", None)
            st.session_state["user_id"] = result.user.id
            st.session_state["user_email"] = result.user.email
            if result.session and result.session.refresh_token:
                save_session_cookie(result.session.refresh_token)
            from src.notifications import notifier_connexion
            notifier_connexion(result.user.email)
            st.rerun()
        else:
            st.error(t("auth.invalid_code"))
    return None


ROLE_LABELS = {
    "fondateur": "Fondateur·rice / porteur de projet",
    "equipe": "Équipe opérationnelle",
    "partenaire": "Partie prenante externe",
    "usager": "Usager régulier",
    "steward": "Steward (je continue à nourrir ce lieu)",
    "autre": "Autre",
}


def _admin_store_or_error(silent: bool = False):
    """get_admin_store(), mais affiche un message clair dans l'UI plutôt que
    de laisser planter l'onglet si SUPABASE_SERVICE_KEY manque — ce repli
    silencieux (avant : écriture vers une base SQLite locale jamais relue)
    est exactement ce qui a fait "disparaître" un lieu coché pour le
    Portfolio en production. Renvoie None si indisponible ; l'appelant doit
    vérifier avant d'utiliser le store retourné.

    `silent=True` pour un appel de lecture fait pour TOUT visiteur d'une
    fiche (ex. résoudre la liste des contributeurs) : un visiteur non-admin
    ne peut rien faire de ce message et ne devrait pas voir une bannière
    d'erreur rouge à chaque ouverture de fiche pour un problème de
    configuration qui ne le concerne pas."""
    try:
        return get_admin_store()
    except RuntimeError as exc:
        if not silent:
            st.error(str(exc))
        return None


def contribution_selector(store, user_id: str):
    """Sélection du lieu/rôle pour l'Entretien — affichée dans le corps de
    l'onglet lui-même (pas dans la barre latérale) : ce choix ne conditionne
    QUE cet onglet (Assistant RAG, Annuaire, Administration n'en ont pas
    besoin), et le montrer dans la barre latérale le faisait apparaître sur
    tous les onglets sans raison, y compris ceux où il n'a aucun effet."""
    st.subheader(t("contribution.title"))
    # Tous les lieux recensés (pas seulement les siens) : n'importe quel
    # utilisateur connecté peut devenir contributeur/steward d'un lieu créé
    # par quelqu'un d'autre (cf. bouton "Continuer à nourrir" de l'Annuaire).
    tous_les_lieux = store.list_tiers_lieux()
    noms_existants = sorted(l.nom for l in tous_les_lieux)

    preselect_lieu = st.session_state.pop("preselect_lieu", None)
    preselect_role = st.session_state.pop("preselect_role", None)

    col_lieu, col_role = st.columns(2)
    with col_lieu:
        # Un seul champ (au lieu d'un sélecteur "— Nouveau lieu —" + un champ
        # texte séparé) : accept_new_options fait apparaître les lieux déjà
        # recensés correspondant à ce qui est tapé, lettre après lettre — de
        # quoi rejoindre un lieu existant plutôt que d'en créer un doublon par
        # inadvertance (get_or_create_tiers_lieu ne détecte que les noms
        # rigoureusement identiques, pas une faute de frappe ou une variante).
        # Taper un nom qui ne correspond à aucune suggestion crée un nouveau
        # lieu, comme avant.
        index_lieu = noms_existants.index(preselect_lieu) if preselect_lieu in noms_existants else None
        nom_lieu = st.selectbox(
            t("contribution.lieu_label"), options=noms_existants, index=index_lieu,
            accept_new_options=True, placeholder=t("contribution.nom_nouveau_lieu"),
        )
        nom_lieu = (nom_lieu or "").strip()

    role_options = [r.value for r in Role]
    index_role = role_options.index(preselect_role) if preselect_role in role_options else 0
    with col_role:
        role = st.selectbox(
            t("contribution.role_label"),
            options=role_options,
            index=index_role,
            format_func=lambda r: t(f"role.{r}"),
        )
    return nom_lieu, role


def _slug_campagne(texte: str) -> str:
    """'KA122 Mobilité !' -> 'ka122-mobilite' — minuscules, accents retirés,
    tout ce qui n'est pas alphanumérique devient un tiret (dédoublonnés,
    bords retirés). Pas d'unicité imposée en base : un doublon résout au
    premier trouvé (voir _campagne_depuis_url), un risque jugé mineur plutôt
    que de bloquer la création d'une campagne pour ça."""
    import re
    import unicodedata
    sans_accents = unicodedata.normalize("NFKD", (texte or "").lower()).encode("ascii", "ignore").decode()
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", sans_accents)).strip("-")[:60]


def _campagne_depuis_url(campagnes_actives: list):
    """Résout ?campagne=<code-ou-uuid> (lien direct, ex. flyer/QR code) vers
    une campagne ACTIVE — accepte aussi bien le code court (CampagnePrioritaire
    .code, lisible, à définir côté admin) que l'uuid brut (toujours valable,
    y compris avant qu'un code soit défini). None si le paramètre est absent,
    ou s'il ne correspond à aucune campagne actuellement active (expirée,
    supprimée, faute de frappe) — jamais une erreur, juste pas d'auto-sélection."""
    code_url = st.query_params.get("campagne")
    if not code_url:
        return None
    return next((c for c in campagnes_actives if code_url in (c.code, c.id)), None)


def _campagne_en_cours_pour_lieu(store, nom_lieu: str, campagnes_actives: list):
    """(campagne, stats) de la campagne active que CE lieu a déjà commencé à
    renseigner ACTIVEMENT via l'entretien conversationnel (par n'importe quel
    contributeur), ou (None, None) si aucune. Détecté AVANT que le mode ne
    soit choisi, pour ne pas proposer "Remplir une campagne en cours" comme
    si de rien n'était à quelqu'un qui y a déjà répondu partiellement — voir
    le sélecteur dans entretien_tab.

    "Entamée" = au moins une réponse marquée campagne_id == cette campagne
    (voir Store.save_answer / get_campagne_ids_entames), PAS simplement un
    champ qui a déjà une valeur par ailleurs (import en masse, entretien
    général sans rapport avec cette campagne...) — un simple recoupement de
    données ne doit jamais être pris pour un engagement actif sur cette
    campagne. Signalé concrètement : "Continuer" proposé pour une campagne
    jamais entamée en vrai, les champs recoupant uniquement des données
    importées/générales. Une fois confirmée entamée, la progression affichée
    (stats) redevient la vue complète, toutes sources confondues — seule la
    détection est restreinte aux réponses actives.

    Réutilise donnees_annuaire() (mis en cache, déjà chargé pour la grille
    de l'Annuaire) plutôt qu'un store.list_tiers_lieux() frais à chaque
    visite de l'entretien — même raisonnement que la légèreté de l'accueil
    (src/donnees_observatoire.py::stats_reseau)."""
    if not campagnes_actives or not nom_lieu:
        return None, None
    lieux, _ = donnees_annuaire()
    lieu_existant = next((l for l in lieux if l.nom.strip().lower() == nom_lieu.strip().lower()), None)
    if lieu_existant is None:
        return None, None
    campagnes_entamees = store.get_campagne_ids_entames(lieu_existant.id)
    if not campagnes_entamees:
        return None, None
    reponses_lieu = store.get_answers(lieu_existant.id)
    for campagne in campagnes_actives:
        if campagne.id not in campagnes_entamees:
            continue
        stats = campagne_completion_stats(reponses_lieu, campagne.champ_ids)
        if stats and stats["repondus"] > 0:
            return campagne, stats
    return None, None


def _contexte_court_campagne(campagne) -> str:
    """Petit mot de contexte sous chaque campagne proposée : première phrase
    de sa description (tronquée), suivie de la date de clôture."""
    import re
    description = (campagne.description or "").strip()
    phrase = re.split(r"(?<=[.!?])\s|\n", description, maxsplit=1)[0].strip() if description else ""
    if len(phrase) > 160:
        phrase = phrase[:157].rsplit(" ", 1)[0] + "…"
    fin = ""
    if campagne.date_fin:
        try:
            from datetime import date
            d = date.fromisoformat(str(campagne.date_fin)[:10])
            fin = t("entretien.campagne_jusquau", date=d.strftime("%d/%m/%Y"))
        except ValueError:
            pass
    return " · ".join(p for p in (phrase, fin) if p)


def _selecteur_campagnes(campagnes_actives: list, mode_key: str, campagne_id_key: str) -> None:
    """Choix explicite parmi PLUSIEURS campagnes actives en parallèle — un
    simple bouton ne suffit plus à distinguer laquelle rejoindre. Le
    résultat (mode_key="campagne" + campagne_id_key) restreint ensuite
    CollecteToolHandler à cette seule campagne (voir campagne_id et
    _campagnes_actives_pertinentes dans collecte_tools.py) plutôt que de les
    fusionner toutes, comme c'était le cas avant quand une seule campagne à
    la fois pouvait être active."""
    ids = [c.id for c in campagnes_actives]
    par_id = {c.id: c for c in campagnes_actives}
    choix = st.radio(
        t("entretien.choisir_campagne_label"), options=ids, index=None,
        format_func=lambda cid: par_id[cid].titre,
        captions=[_contexte_court_campagne(c) for c in campagnes_actives],
        key=f"choix_campagne::{mode_key}",
    )
    if st.button(t("entretien.commencer_campagne_btn"), use_container_width=True, disabled=choix is None):
        campagne = par_id[choix]
        st.session_state[mode_key] = "campagne"
        st.session_state[campagne_id_key] = campagne.id
        st.rerun()
    st.caption(t("entretien.mode_campagne_caption"))


def _maj_completion(store, state: dict, ouverture: bool = False) -> None:
    """Recalcule et stocke le % de complétion du formulaire de campagne en
    cours dans `state` (None si on n'est pas en train de répondre à une
    campagne prioritaire — voir CollecteToolHandler.campagne_completion) :
    l'entretien général n'a pas de ligne d'arrivée, une barre de progression
    dessus induirait en erreur plutôt que d'aider. Appelé une seule fois par
    tour de conversation (pas à chaque re-render de la page) — même logique
    que la résolution de tiers_lieu/contributeur juste au-dessus : un appel
    de plus par tour est négligeable à côté de l'appel LLM qui vient de se
    produire, mais en ajouter un à chaque rerun de la page (bien plus
    fréquent) réintroduirait exactement la lenteur déjà corrigée ailleurs
    dans cet onglet."""
    state["completion"] = state["agent"].tool_handler.campagne_completion()
    completion = state["completion"]
    if (completion and completion["pourcentage"] >= 50 and state.get("campagne_titre")
            and not state.get("notif_mi_chemin_envoyee")):
        # Une seule fois au total, pas une fois par session : on ne notifie
        # que le FRANCHISSEMENT des 50% pendant cette session. Un répondant
        # qui revient sur une campagne déjà à mi-chemin ou plus (ouverture
        # d'une nouvelle session) a déjà été notifié la fois où il a franchi
        # le seuil — on marque le flag sans renvoyer d'email. Le flag reste
        # même si la progression redescend ensuite (réponse effacée).
        state["notif_mi_chemin_envoyee"] = True
        if ouverture:
            return
        _notifier_mi_chemin_campagne(store, state, completion["pourcentage"])


def _notifier_mi_chemin_campagne(store, state: dict, pourcentage: int) -> None:
    from src.notifications import notifier_mi_chemin_campagne
    answers = store.get_answers(state["tiers_lieu_id"], state["contributeur_id"])
    reponses = []
    for champ_id in state.get("campagne_champ_ids") or []:
        valeur = answers.get(champ_id)
        if valeur in (None, ""):
            continue
        if champ_id.startswith("libre::"):
            continue
        champ = get_field(champ_id)
        reponses.append((champ.label if champ else champ_id, valeur))
    notifier_mi_chemin_campagne(
        nom_lieu=state.get("nom_lieu") or "?", role_label=ROLE_LABELS.get(state["role"], state["role"]),
        campagne_titre=state["campagne_titre"], pourcentage=pourcentage, reponses=reponses,
    )


_MESSAGE_ERREUR_AGENT = (
    "L'agent n'a pas pu répondre (problème réseau ou service momentanément "
    "indisponible). Réessayez dans quelques instants — rien n'est perdu."
)


def _agent_send_surveille(agent, message: str) -> Optional[str]:
    """Enveloppe `agent.send` : un aléa réseau/API (l'appel Claude repose sur
    httpx/HTTP2, sujet à des coupures transitoires — voir la panne du
    2026-09-15) faisait planter toute la conversation (entretien ou
    Bibliothèque) avec une trace Python brute et illisible pour un
    répondant non technique. Retourne None sur échec ; l'historique reste
    intact côté appelant, la personne peut retenter."""
    try:
        return agent.send(message)
    except Exception:
        st.error(_MESSAGE_ERREUR_AGENT)
        return None


def _agent_stream_surveille(agent, message: str, etat: dict):
    """Variante générateur de _agent_send_surveille, pour st.write_stream()
    (voir agent.send_stream) : le texte s'affiche au fil de sa génération
    plutôt que d'attendre la réponse complète — perçu bien plus rapide,
    même si le temps de réponse réel du modèle ne change pas.

    st.write_stream() ne peut pas renvoyer None sur échec (il retourne
    toujours la concaténation de ce qui a été cédé) : `etat` est un dict
    mutable partagé avec l'appelant, qui y lit après coup si un aléa réseau
    a coupé le flux, pour afficher l'erreur au bon endroit (st.error, pas
    noyée dans la bulle de réponse) sans dupliquer l'essai/erreur ici."""
    try:
        yield from agent.send_stream(message)
    except Exception:
        etat["echec"] = True


def _transmettre_source_entretien(store, state: dict, nom_lieu: str, texte_brut: str,
                                   source_label: str, label_affiche: str) -> None:
    """Fait analyser `texte_brut` (site web / fichier déposé / texte collé)
    par le même pipeline d'extraction léger que le crawl admin (voir
    web_crawl.extraire_essentiel), puis injecte le résumé dans la
    conversation d'entretien en cours comme un tour normal — l'agent
    l'exploite via ses tools habituels (save_answer/save_free_text_note, voir
    la règle dédiée dans collecte_agent.SYSTEM_PROMPT) plutôt que de passer
    par un chemin de sauvegarde séparé, hors du fil de l'entretien."""
    from src.agent.web_crawl import extraire_essentiel

    with st.spinner("Analyse en cours..."):
        resume = extraire_essentiel(store, state["tiers_lieu_id"], nom_lieu, texte_brut, source_label)
    if not resume:
        st.info("Rien d'exploitable n'a été trouvé dans cette source.")
        return
    state["history"].append(("user", label_affiche))
    message = f"[Document transmis par le répondant — {source_label}]\n\n{resume}"
    with st.spinner(t("entretien.agent_reflechit")):
        reply = _agent_send_surveille(state["agent"], message)
    if reply is None:
        return
    state["history"].append(("assistant", reply))
    _maj_completion(store, state)
    # Recap affiché une fois juste après le rerun (voir plus bas dans
    # entretien_tab), et l'encart forcé à se refermer : sans ces deux points,
    # le formulaire restait ouvert et occupait l'écran, masquant la réponse
    # de l'agent qui suit juste en dessous dans l'historique.
    state["dernier_apport"] = {"label": label_affiche, "resume": resume}
    state["panneau_source_version"] = state.get("panneau_source_version", 0) + 1
    st.rerun()



def _soumettre_reponse_rapide(store, state: dict, champ_id: str, label: str, valeur) -> None:
    """Enregistre directement (comme le ferait l'agent via save_answer, sans
    passer par un aller-retour LLM pour la sauvegarde elle-même), puis
    informe la conversation en cours pour qu'elle réagisse et enchaîne
    naturellement — voir la règle dédiée dans collecte_agent.SYSTEM_PROMPT
    pour que l'agent ne réenregistre jamais cette réponse lui-même."""
    handler = state["agent"].tool_handler
    handler.execute("save_answer", {"champ_id": champ_id, "valeur": valeur})
    if isinstance(valeur, list):
        valeur_affichee = ", ".join(str(v) for v in valeur) if valeur else t("entretien.reponse_rapide_aucun")
    elif isinstance(valeur, bool):
        valeur_affichee = t("entretien.reponse_rapide_oui") if valeur else t("entretien.reponse_rapide_non")
    else:
        valeur_affichee = str(valeur)
    state["history"].append(("user", t("entretien.reponse_rapide_message", label=label, valeur=valeur_affichee)))
    message = f"[Réponse via sélection rapide — déjà enregistrée] {label} : {valeur_affichee}"
    with st.spinner(t("entretien.agent_reflechit")):
        reply = _agent_send_surveille(state["agent"], message)
    if reply is None:
        return
    state["history"].append(("assistant", reply))
    _maj_completion(store, state)
    st.rerun()


def _widget_reponse_rapide(store, state: dict, field: dict) -> None:
    champ_id = field["id"]
    label = field["label"]
    cle = f"qr::{state['tiers_lieu_id']}::{champ_id}"
    type_champ = field["type"]

    if type_champ == "boolean":
        st.caption(label)
        col_oui, col_non = st.columns(2)
        with col_oui:
            if st.button(t("entretien.reponse_rapide_oui_btn"), key=f"{cle}::oui", use_container_width=True):
                _soumettre_reponse_rapide(store, state, champ_id, label, True)
        with col_non:
            if st.button(t("entretien.reponse_rapide_non_btn"), key=f"{cle}::non", use_container_width=True):
                _soumettre_reponse_rapide(store, state, champ_id, label, False)
        return

    if type_champ == "single_choice":
        options = field.get("options") or []
        choix = st.radio(label, options=options, key=f"{cle}::radio", index=None)
        if choix is not None and st.button(t("entretien.reponse_rapide_repondre_btn"), key=f"{cle}::btn"):
            _soumettre_reponse_rapide(store, state, champ_id, label, choix)
        return

    if type_champ == "multi_choice":
        options = field.get("options") or []
        choix = st.multiselect(label, options=options, key=f"{cle}::multi",
                                max_selections=field.get("max_choices"))
        if st.button(t("entretien.reponse_rapide_repondre_btn"), key=f"{cle}::btn", disabled=not choix):
            _soumettre_reponse_rapide(store, state, champ_id, label, choix)
        return

    if type_champ == "scale_1_5":
        valeur = st.select_slider(label, options=[1, 2, 3, 4, 5], key=f"{cle}::scale")
        if st.button(t("entretien.reponse_rapide_repondre_btn"), key=f"{cle}::btn"):
            _soumettre_reponse_rapide(store, state, champ_id, label, valeur)
        return


def _panneau_choix_rapide(store, state: dict) -> None:
    """Case à cocher/boutons pour LA prochaine question à choix (booléen,
    choix simple/multiple, échelle 1-5) de la section en cours, en
    alternative à taper une réponse. Une seule à la fois — comme l'agent
    lui-même n'en pose jamais plusieurs d'un coup — même si get_current_
    section en renvoie plusieurs : répondre à celle-ci fait apparaître la
    suivante au tour suivant, jamais une pile de plusieurs questions
    d'un coup."""
    try:
        section = state["agent"].tool_handler.execute("get_current_section", {})
    except Exception:
        return
    champs = champs_choix_rapide(section)
    if not champs:
        return
    # Plus d'expander : ce panneau vit désormais dans la colonne d'outils à
    # droite de la conversation (voir entretien_tab), toujours visible plutôt
    # que caché derrière un clic supplémentaire — il ne s'affiche de toute
    # façon déjà que lorsqu'une question à choix est en attente.
    st.markdown(f"**{t('entretien.panneau_reponse_rapide_titre')}**")
    _widget_reponse_rapide(store, state, champs[0])


MODELES_CHAT = {
    "rapide": ("Rapide (Haiku)", "claude-haiku-4-5-20251001"),
    "equilibre": ("Équilibré (Sonnet)", "claude-sonnet-5"),
    "approfondi": ("Approfondi (Opus)", "claude-opus-5-5"),
}


def _notifier_reponse_prete() -> None:
    """Petit bip (Web Audio API, aucun fichier audio à charger) joué une
    fois qu'une réponse de l'agent vient d'arriver — signalé confus par un
    utilisateur : le texte grisé pendant le rerun Streamlit est le seul
    signal natif que la page travaille, facile à rater. Rendu juste avant un
    st.rerun() qui va de toute façon effacer ce composant au tour suivant :
    le son se déclenche à l'exécution du script JS, pas à l'affichage
    durable du composant, donc ça reste sans effet visuel résiduel."""
    components.html(
        """<script>
        try {
            const ctx = new (window.AudioContext || window.webkitAudioContext)();
            const osc = ctx.createOscillator();
            const gain = ctx.createGain();
            osc.connect(gain); gain.connect(ctx.destination);
            osc.frequency.value = 880;
            gain.gain.setValueAtTime(0.15, ctx.currentTime);
            gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.25);
            osc.start(); osc.stop(ctx.currentTime + 0.25);
        } catch (e) {}
        </script>""",
        height=0,
    )


# ---------- Entrée directe (?campagne=... ou ?entretien=general) ----------
# Un flyer/QR code amène directement sur l'entretien, sans jamais passer par
# l'accueil normal de l'app — colonne de gauche masquée et habillage dédié
# pendant toute la session d'entretien (pas seulement l'écran d'ouverture :
# même logique que le reste de cette page, re-rendue à chaque tour de chat),
# pour une arrivée qui "embarque" directement plutôt que de ressembler à
# n'importe quel autre onglet de l'app. Décision explicite (voir discussion) :
# cet habillage dure toute la session, le répondant n'a plus accès à la
# navigation standard tant qu'il reste sur cette page.
_CSS_ENTREE_DIRECTE = """<style>
[data-testid="stSidebar"], [data-testid="stSidebarCollapseButton"], [data-testid="stSidebarNav"],
[data-testid="stToolbar"], [data-testid="stMainMenu"], #MainMenu { display: none !important; }

@keyframes sp-pulse-glow {
  0%, 100% { opacity: 0.55; transform: scale(1); }
  50% { opacity: 1; transform: scale(1.08); }
}
@keyframes sp-drift {
  0% { background-position: 0 0; }
  100% { background-position: 120px 120px; }
}

.sp-portail {
  position: relative;
  margin: -1rem -1rem 2rem -1rem;
  padding: 3rem 1.5rem 2.75rem;
  overflow: hidden;
  border-radius: 0 0 28px 28px;
  background:
    radial-gradient(ellipse 60% 50% at 18% 0%, color-mix(in srgb, var(--sp-accent) 22%, transparent), transparent 70%),
    radial-gradient(ellipse 50% 60% at 85% 15%, color-mix(in srgb, var(--sp-accent) 15%, transparent), transparent 70%),
    var(--sp-bg);
  border-bottom: 1px solid var(--sp-border-soft);
}
.sp-portail::before {
  content: "";
  position: absolute; inset: 0;
  background-image: linear-gradient(var(--sp-border-soft) 1px, transparent 1px),
                     linear-gradient(90deg, var(--sp-border-soft) 1px, transparent 1px);
  background-size: 42px 42px;
  opacity: 0.35;
  mask-image: radial-gradient(ellipse 80% 70% at 50% 15%, black 20%, transparent 75%);
  -webkit-mask-image: radial-gradient(ellipse 80% 70% at 50% 15%, black 20%, transparent 75%);
  animation: sp-drift 14s linear infinite;
}
.sp-portail-contenu { position: relative; max-width: 760px; margin: 0 auto; text-align: center; }
.sp-encart {
  text-align: left; max-width: 620px; margin: 1.5rem auto 0;
  background: color-mix(in srgb, var(--sp-bg-elevated) 70%, transparent);
  border: 1px solid var(--sp-border-soft); border-radius: 16px;
  padding: 1.1rem 1.4rem;
}
.sp-encart p { margin: 0; }
.sp-encart p + p { margin-top: 0.7em; }
.sp-badge {
  display: inline-flex; align-items: center; gap: 0.5em;
  font-family: 'JetBrains Mono', ui-monospace, monospace;
  font-size: 0.72rem; letter-spacing: 0.14em; text-transform: uppercase;
  color: var(--sp-accent) !important; border: 1px solid var(--sp-border);
  border-radius: 999px; padding: 0.3em 0.9em; margin-bottom: 1.1rem;
  box-shadow: var(--sp-glow);
}
.sp-badge::before {
  content: ""; width: 7px; height: 7px; border-radius: 50%; flex: none;
  background: var(--sp-accent); box-shadow: 0 0 8px 1px var(--sp-accent);
  animation: sp-pulse-glow 1.8s ease-in-out infinite;
}
.sp-portail h1 {
  font-family: 'Sora', sans-serif !important; font-weight: 800 !important;
  font-size: clamp(1.6rem, 4.2vw, 2.5rem); line-height: 1.14;
  margin: 0 0 0.6rem !important; letter-spacing: -0.015em; color: var(--sp-text) !important;
}
.sp-portail p {
  font-size: 1.02rem; color: var(--sp-text-muted) !important; margin: 0; line-height: 1.5;
}
@media (prefers-reduced-motion: reduce) {
  .sp-portail::before, .sp-badge::before { animation: none; }
}
</style>"""


def _mode_entree_directe_actif() -> bool:
    """True si cette session a été ouverte (une fois) via un lien direct
    (?campagne=... ou ?entretien=general) — mémorisé en session_state pour
    rester actif tout le reste de la session même si les query params
    disparaissent en cours de route (certains reruns Streamlit les
    réinitialisent), conformément à la décision de garder l'habillage sur
    toute la session, pas juste l'écran d'ouverture."""
    if st.query_params.get("campagne") or st.query_params.get("entretien") == "general":
        st.session_state["_mode_entree_directe"] = True
    return bool(st.session_state.get("_mode_entree_directe"))


def _hero_entree_directe(store) -> None:
    """Bannière "portail" remplaçant le titre standard quand l'entretien est
    atteint via un lien direct — le titre reflète la campagne visée (lien
    ?campagne=...) quand elle se résout encore à une campagne active, sinon
    un message générique (lien expiré, ou ?entretien=general). Le CSS
    (_CSS_ENTREE_DIRECTE) est déjà injecté par page_entretien(), avant même
    l'écran de connexion — pas réinjecté ici.

    Le sous-titre reprend la description propre à la campagne (renseignée
    côté admin, voir administration_tab) quand elle existe — un visiteur qui
    arrive par un lien direct (flyer, QR code, bouton "Candidater" d'un site
    partenaire) n'a pas forcément vu le contexte ailleurs, contrairement à
    quelqu'un qui navigue depuis le portail Space2 : ce rappel se place donc
    uniquement ici, en amont du chat, pas dans entretien_tab (menu normal)."""
    titre, sous_titre = t("entretien.hero_general_titre"), t("entretien.hero_general_sous_titre")
    code_url = st.query_params.get("campagne")
    if code_url:
        campagne = _campagne_depuis_url(store.get_active_campagnes_prioritaires())
        if campagne is not None:
            titre = campagne.titre
            sous_titre = campagne.description or t("entretien.hero_campagne_sous_titre")
    # Un paragraphe par ligne (pas de <br> à l'intérieur d'un seul <p>) :
    # une description saisie comme plusieurs phrases/idées distinctes (une
    # par ligne dans le formulaire admin) doit se lire comme des paragraphes
    # séparés, pas comme un unique bloc de texte centré peu lisible.
    paragraphes = "".join(
        f"<p>{html.escape(ligne)}</p>" for ligne in sous_titre.splitlines() if ligne.strip()
    )
    st.markdown(
        f"""<div class="sp-portail"><div class="sp-portail-contenu">
        <div class="sp-badge">{html.escape(t("entretien.hero_badge"))}</div>
        <h1>{html.escape(titre)}</h1>
        <div class="sp-encart">{paragraphes}</div>
        </div></div>""",
        unsafe_allow_html=True,
    )


def entretien_tab(store, user_id: str):
    mode_entree_directe = _mode_entree_directe_actif()
    if mode_entree_directe:
        _hero_entree_directe(store)
    else:
        st.title(t("entretien.title"))
    nom_lieu, role = contribution_selector(store, user_id)
    if not nom_lieu:
        st.info(t("contribution.choisir_pour_demarrer"))
        return
    if not os.environ.get("ANTHROPIC_API_KEY"):
        st.error(t("entretien.anthropic_manquant"))
        return

    # tiers_lieu/contributeur ne sont résolus qu'à la création de la session
    # (pas à chaque message : chaque envoi redéclenche tout le script, et les
    # re-résoudre à chaque fois ajoutait 2 aller-retours réseau à chaque
    # message sur Supabase, pour rien la plupart du temps). Le blocage d'un
    # contributeur reste appliqué : c'est la lecture agrégée (get_answers /
    # get_all_answers_by_contributeur, filtrée par bloque) qui l'exclut
    # réellement des synthèses, pas cette vérification d'accueil — un blocage
    # décidé en cours de session prend effet à la prochaine session plutôt
    # qu'au message suivant, ce qui est un compromis acceptable.
    session_key = f"agent::{nom_lieu}::{role}"
    mode_key = f"mode_entretien::{session_key}"
    campagne_id_key = f"campagne_id::{session_key}"
    if session_key not in st.session_state and mode_key not in st.session_state:
        campagnes_actives = store.get_active_campagnes_prioritaires()
        # Lien direct vers une campagne précise (?campagne=<code-ou-uuid>,
        # ex. flyer/QR code imprimé — voir _campagne_depuis_url) : une fois
        # le lieu choisi ci-dessus par contribution_selector, on saute
        # directement en mode campagne SANS repasser par "Par où commencer ?"
        # — c'est tout l'intérêt du lien, l'internaute n'a plus qu'à taper
        # son lieu une fois connecté. Un code qui ne correspond plus à
        # aucune campagne ACTIVE (expirée, supprimée, faute de frappe)
        # retombe sur l'écran normal plutôt que de bloquer la contribution.
        campagne_url = _campagne_depuis_url(campagnes_actives)
        if campagne_url is not None:
            st.session_state[mode_key] = "campagne"
            st.session_state[campagne_id_key] = campagne_url.id
        elif st.query_params.get("entretien") == "general":
            # Lien direct vers l'entretien général (?entretien=general) :
            # respecte quand même une campagne déjà ENTAMÉE pour ce lieu
            # plutôt que de l'ignorer (même détection que le bouton
            # "Continuer" ci-dessous) — sinon un répondant déjà engagé sur
            # une campagne perdrait sa progression en suivant ce lien.
            campagne_en_cours, _ = _campagne_en_cours_pour_lieu(store, nom_lieu, campagnes_actives)
            if campagne_en_cours is not None:
                st.session_state[mode_key] = "campagne"
                st.session_state[campagne_id_key] = campagne_en_cours.id
            else:
                st.session_state[mode_key] = "histoire"
        else:
            if st.query_params.get("campagne"):
                st.info(t("entretien.lien_campagne_expire"))
            st.subheader(t("entretien.par_ou_commencer"))
            # Description en légende toujours visible sous le bouton plutôt
            # qu'en tooltip au survol (help=) : le tooltip natif de Streamlit
            # se superposait au titre "Par où commencer ?" juste au-dessus
            # (bug de positionnement du composant lui-même, pas une
            # régression de ce thème) — signalé confus par un utilisateur.
            # Une légende visible en permanence est aussi plus accessible
            # (pas de survol sur mobile).
            col1, col2, col3 = st.columns(3)
            with col1:
                if st.button(t("entretien.mode_histoire_btn"), use_container_width=True):
                    st.session_state[mode_key] = "histoire"
                    st.rerun()
                st.caption(t("entretien.mode_histoire_caption"))
            with col2:
                campagne_en_cours, progression_en_cours = _campagne_en_cours_pour_lieu(
                    store, nom_lieu, campagnes_actives)
                if campagne_en_cours is not None:
                    # Ce lieu a déjà répondu à une partie de cette campagne
                    # (par ce répondant ou un autre contributeur) : proposer
                    # de CONTINUER, jamais "Remplir une campagne en cours"
                    # comme si de rien n'était — signalé concrètement :
                    # l'agent réintroduisait la campagne depuis le début et
                    # redemandait s'il voulait y participer, alors qu'il
                    # avait déjà répondu à 8 questions. Les autres campagnes
                    # actives (s'il y en a) restent accessibles juste en
                    # dessous, repliées — troisième choix explicite demandé :
                    # continuer celle-ci / en rejoindre une autre / continuer
                    # l'histoire hors campagne (col1, inchangé).
                    label = t("entretien.continuer_campagne_btn", titre=campagne_en_cours.titre,
                              repondus=progression_en_cours["repondus"], total=progression_en_cours["total"])
                    if st.button(label, use_container_width=True):
                        st.session_state[mode_key] = "campagne"
                        st.session_state[campagne_id_key] = campagne_en_cours.id
                        st.rerun()
                    st.caption(t("entretien.continuer_campagne_caption"))
                    autres_campagnes = [c for c in campagnes_actives if c.id != campagne_en_cours.id]
                    if autres_campagnes:
                        with st.expander(t("entretien.autre_campagne_expander")):
                            _selecteur_campagnes(autres_campagnes, mode_key, campagne_id_key)
                elif campagnes_actives:
                    # Aucune campagne encore entamée : toutes les campagnes
                    # en cours sont listées, chacune avec un mot de contexte,
                    # et le répondant choisit — voir _selecteur_campagnes.
                    st.markdown(f"**{t('entretien.mode_campagne_btn')}**")
                    st.caption(t("entretien.mode_campagne_caption"))
                    _selecteur_campagnes(campagnes_actives, mode_key, campagne_id_key)
                else:
                    st.button(t("entretien.mode_campagne_btn_vide"), use_container_width=True, disabled=True)
            with col3:
                if st.button(t("entretien.mode_besoins_btn"), use_container_width=True):
                    st.session_state[mode_key] = "besoins"
                    st.rerun()
                st.caption(t("entretien.mode_besoins_caption"))
            return
    mode_entretien = st.session_state.get(mode_key, "histoire")

    if session_key not in st.session_state:
        tiers_lieu = store.get_or_create_tiers_lieu(user_id, nom_lieu)
        contributeur = store.get_or_create_contributeur(user_id, tiers_lieu.id, role)
        if contributeur.bloque:
            st.error(t("entretien.contributeur_bloque"))
            return

        # Le nom du lieu est déjà connu (saisi dans la barre latérale) : on le
        # pré-remplit comme réponse pour que l'entretien ne redemande jamais
        # "quel est le nom de votre lieu ?" en première question.
        reponses_initiales = store.get_answers(tiers_lieu.id, contributeur.id)
        if reponses_initiales.get("nom_lieu") is None:
            store.save_answer(tiers_lieu.id, contributeur.id, "nom_lieu", tiers_lieu.nom)
        session = store.get_or_start_session(tiers_lieu.id, contributeur.id)
        campagne_id_actuelle = st.session_state.get(campagne_id_key)
        handler = CollecteToolHandler(store, tiers_lieu.id, contributeur.id, session, Role(role),
                                       mode_entretien=mode_entretien, campagne_id=campagne_id_actuelle)
        agent = CollecteAgent(handler, store=store, tiers_lieu_id=tiers_lieu.id, user_id=user_id)
        st.session_state[session_key] = {
            "agent": agent, "history": [],
            "tiers_lieu_id": tiers_lieu.id, "contributeur_id": contributeur.id, "role": role,
            "nom_lieu": tiers_lieu.nom,
        }
        # Campagne déjà entamée pour ce lieu (par ce répondant ou un autre
        # contributeur) : l'agent ne doit pas réintroduire la campagne depuis
        # le début ni redemander s'il veut y participer — voir
        # _instruction_campagne dans collecte_agent.py.
        campagne_titre = campagne_progression = campagne_champ_ids = None
        if mode_entretien == "campagne" and campagne_id_actuelle:
            campagne_choisie = next(
                (c for c in store.get_active_campagnes_prioritaires() if c.id == campagne_id_actuelle), None)
            if campagne_choisie:
                campagne_titre = campagne_choisie.titre
                campagne_champ_ids = campagne_choisie.champ_ids
                campagne_progression = campagne_completion_stats(reponses_initiales, campagne_choisie.champ_ids)
        st.session_state[session_key]["campagne_titre"] = campagne_titre
        st.session_state[session_key]["campagne_champ_ids"] = campagne_champ_ids
        # Premier appel LLM (résumé d'ouverture) : sans spinner, la page
        # restait visuellement figée le temps de cet appel (plusieurs
        # secondes), juste après avoir choisi/créé le lieu — perçu comme un
        # gel plutôt qu'un chargement.
        with st.spinner("Préparation de l'entretien..."):
            opening = _agent_send_surveille(agent, opening_message(
                store, tiers_lieu.id, nom_lieu=tiers_lieu.nom,
                contributeur_id=contributeur.id, role_label=ROLE_LABELS[role],
                mode_entretien=mode_entretien,
                campagne_titre=campagne_titre, campagne_progression=campagne_progression,
            ))
        if opening is None:
            # Rien d'affichable dans state["history"] tant que l'ouverture n'a
            # pas réussi : on retire la session pour repartir proprement au
            # prochain essai plutôt que de laisser un entretien à moitié amorcé.
            del st.session_state[session_key]
            return
        st.session_state[session_key]["history"].append(("assistant", opening))
        _maj_completion(store, st.session_state[session_key], ouverture=True)

    state = st.session_state[session_key]
    completion = state.get("completion")
    if completion:
        st.progress(
            completion["pourcentage"] / 100,
            text=t("entretien.progression_campagne", pourcentage=completion["pourcentage"],
                   repondus=completion["repondus"], total=completion["total"]),
        )
    # Colonne d'outils à droite plutôt que tout empiler entre l'historique et
    # le champ de saisie — "Transmettre une source" et "Réponse rapide"
    # coupaient le fil de lecture de la conversation (signalé confus par un
    # utilisateur), en plus de repousser le champ de saisie toujours plus bas
    # selon ce qu'il y avait à afficher à cet instant précis.
    col_chat, col_outils = st.columns([3, 1], gap="medium")

    with col_outils:
        if state.get("campagne_titre") and st.session_state.get(campagne_id_key):
            _bouton_dossier_entretien(store, state, session_key, st.session_state[campagne_id_key])
        # Suffixe invisible (espaces de largeur nulle) qui change à chaque
        # analyse réussie : st.expander n'a pas de paramètre `key` dans cette
        # version de Streamlit, et le frontend mémorise l'état ouvert/fermé
        # par identité implicite (position + libellé) — sans ce changement
        # d'identité, `expanded=False` serait ignoré et l'encart resterait
        # ouvert après coup.
        label_panneau_source = t("entretien.transmettre_source_titre") + (
            "​" * state.get("panneau_source_version", 0)
        )
        with st.expander(label_panneau_source, expanded=False):
            st.caption(t("entretien.transmettre_source_caption"))
            url_source = st.text_input(t("entretien.url_a_analyser"), key=f"{session_key}::crawl_url")
            if st.button(t("entretien.analyser_site_btn"), key=f"{session_key}::crawl_url_btn") and url_source.strip():
                from src.agent.web_crawl import fetch_page_text
                url_source = url_source.strip()
                try:
                    with st.spinner(t("entretien.recuperation_page")):
                        texte_brut = fetch_page_text(url_source)
                except Exception as exc:
                    st.error(t("entretien.echec_recuperation_page", erreur=exc))
                    texte_brut = None
                if texte_brut:
                    _transmettre_source_entretien(
                        store, state, nom_lieu, texte_brut, f"le site web ({url_source})",
                        f"📎 Site transmis : {url_source}",
                    )

            fichier = st.file_uploader(t("entretien.deposer_document"), type=["txt", "docx", "pdf"],
                                        key=f"{session_key}::crawl_file")
            if fichier is not None and st.button(t("entretien.analyser_document_btn"), key=f"{session_key}::crawl_file_btn"):
                from src.agent.web_crawl import extraire_texte_fichier
                try:
                    with st.spinner(t("entretien.lecture_document")):
                        texte_brut = extraire_texte_fichier(fichier)
                except Exception as exc:
                    st.error(t("entretien.echec_lecture_document", erreur=exc))
                    texte_brut = None
                if texte_brut and texte_brut.strip():
                    _transmettre_source_entretien(
                        store, state, nom_lieu, texte_brut, f"le document déposé « {fichier.name} »",
                        f"📎 Document transmis : {fichier.name}",
                    )
                elif texte_brut is not None:
                    # extraire_texte_fichier n'a pas levé d'exception, mais n'a
                    # rien extrait (typiquement un PDF scanné, image sans
                    # couche de texte) — sans ce message, l'upload ne
                    # produisait alors AUCUN retour visible, comme si de rien
                    # n'était (signalé confus par un utilisateur : "il n'a pas
                    # l'air de les lire").
                    st.info(t("entretien.document_sans_texte"))

            texte_colle = st.text_area(t("entretien.coller_texte"), key=f"{session_key}::crawl_texte")
            if st.button(t("entretien.analyser_texte_btn"), key=f"{session_key}::crawl_texte_btn") and texte_colle.strip():
                _transmettre_source_entretien(
                    store, state, nom_lieu, texte_colle.strip(), "un texte collé par le répondant",
                    "📎 Texte collé transmis",
                )

        # Affiché une seule fois, juste après l'analyse d'une source transmise
        # (voir _transmettre_source_entretien) — retiré du state immédiatement
        # après ce rendu pour ne pas ressurgir aux tours suivants.
        dernier_apport = state.pop("dernier_apport", None)
        if dernier_apport:
            st.success(t("entretien.apport_integre", label=dernier_apport["label"], resume=dernier_apport["resume"]))

        _panneau_choix_rapide(store, state)

    with col_chat:
        # Conteneur nommé (CSS .st-key-entretien_messages, voir theme.py) :
        # ancre les messages en bas de l'espace disponible plutôt qu'en haut
        # de la page pour une conversation courte — comme ChatGPT/Claude,
        # au lieu d'un grand vide entre les derniers messages et le champ de
        # saisie fixé en bas par Streamlit.
        with st.container(key="entretien_messages"):
            for speaker, text in state["history"]:
                with st.chat_message(speaker):
                    st.write(text)

            # Rendu ICI (dans la même colonne/conteneur que l'historique,
            # juste après) plutôt qu'après un st.rerun() séparé : avec le
            # streaming, le texte commence à s'afficher en quelques instants
            # (le round-trip d'éventuels tool calls avant reste une pause
            # silencieuse, comme le spinner précédent) — plus besoin
            # d'attendre la réponse complète pour donner un premier retour.
            if state.get("file_attente_messages"):
                prochain_message = state["file_attente_messages"][0]
                with st.chat_message("assistant"):
                    echec = {}
                    with st.spinner("L'agent réfléchit…"):
                        reply = st.write_stream(
                            _agent_stream_surveille(state["agent"], prochain_message, echec)
                        )
                if echec.get("echec"):
                    st.error(_MESSAGE_ERREUR_AGENT)
                    # Le message reste en tête de file (pas retiré) : le
                    # prochain rerun retentera automatiquement le même
                    # envoi, sans perdre les messages suivants déjà
                    # accumulés derrière lui dans la file.
                    return
                state["history"].append(("assistant", reply))
                _notifier_reponse_prete()
                _maj_completion(store, state)
                state["file_attente_messages"].pop(0)
                st.rerun()

    lang_code = "fr-FR" if st.session_state.get("ui_lang", "fr") == "fr" else "en-US"
    voice_text = consume_voice_transcript()
    bouton_dictee(lang_code, label=t("voice.dicter_reponse"))
    user_text = st.chat_input(t("chat.entretien_placeholder")) or voice_text
    if user_text:
        # File d'attente (liste), pas une seule valeur : le champ reste actif
        # pendant que l'agent traite un message précédent — plusieurs messages
        # tapés à la suite s'accumulent ici plutôt que d'écraser ou de perdre
        # les précédents, et sont envoyés à l'agent un par un, dans l'ordre.
        state["history"].append(("user", user_text))
        state.setdefault("file_attente_messages", []).append(user_text)
        st.rerun()


def _auto_enrich_one(store, lieu) -> None:
    """Ré-enrichissement automatique et silencieux d'UN SEUL lieu : plus de
    bouton manuel. `enrich_lieu` est idempotent (compare le hash des réponses
    source), donc peu coûteux dans le cas courant (déjà à jour) — appelé à
    l'ouverture de la fiche d'un lieu, jamais pour toute la grille d'un coup
    (24 lieux × 2 requêtes + hash à chaque affichage de l'Annuaire rendait la
    page très lente)."""
    if not (os.environ.get("ANTHROPIC_API_KEY") and RAG_DISPONIBLE):
        return
    from src.agent.enrichissement import enrich_lieu
    try:
        enrich_lieu(store, lieu.id, force=False, nom_lieu=lieu.nom)
    except Exception:
        pass  # une synthèse en échec ne doit jamais bloquer l'affichage de la fiche


@st.dialog(t("fiche_dialog.title"), width="large")
def _fiche_dialog(store, fiche, est_admin: bool, user_id: str):
    lieu = fiche["tiers_lieu"]
    # Vérifié une seule fois par ouverture de fiche, pas une seule fois par
    # session : la clé est réinitialisée à chaque (ré)ouverture (voir plus
    # haut) pour ne pas rejouer le hash-check à chaque interaction interne
    # au dialogue (formulaire, popover...) une fois qu'il est déjà à jour
    # pour CETTE ouverture, sans pour autant rester figé indéfiniment sur
    # une synthèse devenue obsolète après un nouvel apport entre-temps.
    if st.session_state.get("fiche_enrichie_lieu_id") != lieu.id:
        # Généralement rapide (enrich_lieu compare un hash et ne fait rien
        # si les réponses n'ont pas changé) — mais quand un appel LLM part
        # réellement, ça prend plusieurs secondes sans qu'aucun indicateur
        # ne le montrait jusqu'ici, donnant l'impression que la fiche entière
        # est devenue lente.
        with st.spinner("Mise à jour de la synthèse..."):
            _auto_enrich_one(store, lieu)
        st.session_state["fiche_enrichie_lieu_id"] = lieu.id

    if ((lieu.latitude is None or lieu.longitude is None)
            and st.session_state.get("fiche_geocodee_lieu_id") != lieu.id):
        # Comme l'auto-enrichissement ci-dessus : une tentative automatique à
        # l'ouverture plutôt qu'un bouton à penser à cliquer — un bouton
        # manuel (sans réseau ni coût LLM, donc rien à économiser) ne faisait
        # que déplacer le problème sur l'admin au lieu de le résoudre (vécu :
        # Badinage Artistique, toujours sans point après plusieurs essais
        # manuels le temps de penser à y retourner). Jamais bloquant en cas
        # d'échec (adresse absente ou introuvable) : le lieu reste simplement
        # sans point, sans rien demander à personne. lieu.commune en repli :
        # un lieu créé depuis un candidat d'extraction n'a jamais de réponse
        # « adresse » du tout, seulement sa commune posée directement sur la
        # fiche (voir extraction_lieux.creer_lieu_depuis_candidat).
        from src.geocoding import geocoder_lieu_admin

        resultat_geo = geocoder_lieu_admin(store, lieu.id, lieu.pays, commune_connue=lieu.commune)
        st.session_state["fiche_geocodee_lieu_id"] = lieu.id
        if resultat_geo["statut"] == "ok":
            st.rerun()
    derive = store.get_lieu_derive(lieu.id)

    render_fiche_header(store, lieu, derive, nombre_contributeurs=fiche["nombre_contributeurs"])

    col_partager, col_steward = st.columns(2)
    with col_partager:
        with st.popover(t("fiche_dialog.partager"), use_container_width=True):
            lien_partage = f"{URL_BASE_APP}/fiche?lieu={lieu.id}"
            st.caption(t("fiche_dialog.lien_public"))
            st.code(lien_partage, language=None)
    with col_steward:
        if st.button(t("fiche_dialog.revendiquer_steward"), key=f"nourrir_{lieu.id}",
                     use_container_width=True):
            st.session_state["preselect_lieu"] = lieu.nom
            st.session_state["preselect_role"] = "steward"
            st.toast(t("fiche_dialog.steward_toast", nom=lieu.nom), icon="🌱")

    render_fiche_sections(store, lieu, derive)

    if derive:
        with st.expander(t("fiche_dialog.modifier_lien_photo")):
            with st.form(f"liens_{lieu.id}"):
                nouveau_lien = st.text_input(t("fiche_dialog.lien_externe_input"),
                                              value=derive.lien_externe or "")
                nouvelle_photo = st.text_input(t("fiche_dialog.url_photo"),
                                                value=derive.photo_url or "")
                if st.form_submit_button(t("fiche_dialog.enregistrer")):
                    store.update_lieu_derive_liens(lieu.id, nouveau_lien or None, nouvelle_photo or None)
                    invalider_annuaire()
                    st.rerun()

    if est_admin and (lieu.latitude is None or lieu.longitude is None):
        # Le géocodage automatique à l'ouverture (ci-dessus) a déjà été tenté
        # pour cette fiche — s'il n'y a toujours pas de coordonnées à ce
        # stade, soit le lieu n'a aucune adresse connue (cas le plus courant :
        # un lieu créé depuis un candidat d'extraction n'a jamais de réponse
        # « adresse », voir enregistrer_adresse_admin), soit Nominatim ne l'a
        # pas reconnue même avec repli — dans les deux cas, rien d'autre à
        # tenter automatiquement sans qu'un admin la saisisse ou la corrige.
        st.caption(t("fiche_dialog.pas_de_point_carto"))
        adresse_connue = (store.get_public_answers_batch([lieu.id]).get(lieu.id) or {}).get("adresse") or ""
        with st.form(f"adresse_{lieu.id}"):
            nouvelle_adresse = st.text_input(t("fiche_dialog.adresse_input"), value=adresse_connue)
            if st.form_submit_button(t("fiche_dialog.adresse_bouton")) and nouvelle_adresse.strip():
                from src.geocoding import enregistrer_adresse_admin

                with st.spinner(t("fiche_dialog.geocoder_analyse")):
                    resultat_adresse = enregistrer_adresse_admin(
                        store, lieu.id, user_id, nouvelle_adresse, pays=lieu.pays)
                if resultat_adresse["statut"] == "ok":
                    st.rerun()
                else:
                    st.info(t("fiche_dialog.adresse_introuvable"))

    if est_admin:
        with st.expander(t("fiche_dialog.ajouter_info_titre")):
            st.caption(t("fiche_dialog.ajouter_info_aide"))
            with st.form(f"ajouter_info_{lieu.id}", clear_on_submit=True):
                texte_info = st.text_area(t("fiche_dialog.ajouter_info_input"), height=100)
                if st.form_submit_button(t("fiche_dialog.ajouter_info_bouton")) and texte_info.strip():
                    from src.agent.web_crawl import ajouter_info_lieu_admin

                    with st.spinner(t("fiche_dialog.ajouter_info_analyse")):
                        resultat_info = ajouter_info_lieu_admin(store, lieu.id, lieu.nom, user_id, texte_info)
                    if resultat_info["statut"] == "note_directe":
                        st.success(t("fiche_dialog.ajouter_info_note_ok"))
                        st.rerun()
                    elif resultat_info["statut"] == "lien_analyse":
                        st.success(t("fiche_dialog.ajouter_info_lien_ok"))
                        st.rerun()
                    elif resultat_info["statut"] == "rien_d_utile":
                        st.info(t("fiche_dialog.ajouter_info_rien"))
                    else:
                        st.error(t("fiche_dialog.ajouter_info_erreur", erreur=resultat_info.get("erreur", "")))

    with st.expander(t("fiche_dialog.voir_reponses_brutes")):
        for label, entries in fiche["par_champ"].items():
            valeurs = ", ".join(str(e["valeur"]) for e in entries)
            st.markdown(f"**{label}** : {valeurs}")
        if fiche["temoignages"]:
            st.markdown(f"**{t('fiche_dialog.temoignages_libres')}**")
            for temoignage in fiche["temoignages"]:
                st.markdown(f"> {temoignage['texte']}")

    if derive and _est_steward_ou_admin(store, lieu.id, user_id, est_admin):
        st.divider()
        _besoins_mis_en_avant_form(store, lieu, derive)

    if est_admin:
        st.divider()
        _admin_portfolio_form(store, lieu, derive)

    # RLS ne laisse un utilisateur authentifié voir que ses PROPRES lignes
    # contributeurs (policy "user_id = auth.uid()") — list_contributeurs doit
    # donc passer par le store service_role pour voir tous les contributeurs
    # d'un lieu, sans quoi la liste de modération ne montrerait jamais que
    # soi-même.
    admin_store_moderation = _admin_store_or_error(silent=not est_admin)
    contributeurs_lieu = admin_store_moderation.list_contributeurs(lieu.id) if admin_store_moderation else []
    mon_contributeur_interne = next(
        (c for c in contributeurs_lieu if c.user_id == user_id and c.role in ROLES_INTERNES and not c.bloque),
        None,
    )
    if est_admin or mon_contributeur_interne:
        st.divider()
        _historique_et_moderation(store, lieu, contributeurs_lieu, est_admin, user_id)


def _historique_et_moderation(store, lieu, contributeurs_lieu: list, est_admin: bool, user_id: str) -> None:
    with st.expander(t("moderation.historique_titre")):
        st.markdown(f"**{t('moderation.contributeurs_titre')}**")
        for c in contributeurs_lieu:
            col1, col2 = st.columns([4, 1])
            with col1:
                suffixe = t("moderation.vous_suffixe") if c.user_id == user_id else ""
                statut = t("moderation.bloque_suffixe") if c.bloque else ""
                st.write(f"{ROLE_LABELS.get(c.role, c.role)} — `{c.user_id}`{suffixe}{statut}")
            with col2:
                if c.user_id == user_id:
                    pass
                elif c.bloque:
                    if st.button(t("moderation.debloquer"), key=f"unblock_{c.id}"):
                        admin_store = _admin_store_or_error()
                        if admin_store:
                            admin_store.set_contributeur_bloque(c.id, False)
                            planifier_synthese_publique(lieu.id, lieu.nom)
                            st.rerun()
                else:
                    if st.button(t("moderation.bloquer"), key=f"block_{c.id}"):
                        admin_store = _admin_store_or_error()
                        if admin_store:
                            admin_store.set_contributeur_bloque(c.id, True, bloque_par=user_id)
                            planifier_synthese_publique(lieu.id, lieu.nom)
                            st.rerun()

        st.markdown(f"**{t('moderation.signaler_litige_titre')}**")
        options_cible = [None] + [c.id for c in contributeurs_lieu]
        labels_cible = {c.id: f"{ROLE_LABELS.get(c.role, c.role)} — {c.user_id}" for c in contributeurs_lieu}
        with st.form(f"litige_{lieu.id}", clear_on_submit=True):
            description = st.text_area(t("moderation.description_desaccord"))
            cible = st.selectbox(t("moderation.contributeur_concerne"), options=options_cible,
                                  format_func=lambda cid: "—" if cid is None else labels_cible.get(cid, cid))
            if st.form_submit_button(t("moderation.signaler")):
                if not description.strip():
                    st.error(t("moderation.decrire_avant_signaler"))
                else:
                    admin_store = _admin_store_or_error()
                    if admin_store:
                        admin_store.save_litige(Litige(
                            tiers_lieu_id=lieu.id, description=description.strip(),
                            signale_par=user_id, contributeur_vise_id=cible,
                        ))
                        st.success(t("moderation.litige_signale"))
                        st.rerun()

        litiges = store.list_litiges(lieu.id)
        if litiges:
            st.markdown(f"**{t('moderation.litiges_titre')}**")
            for lit in litiges:
                col1, col2 = st.columns([4, 1])
                with col1:
                    marque = t("moderation.resolu") if lit.statut == "resolu" else t("moderation.ouvert")
                    st.write(f"{marque} — {lit.description}")
                with col2:
                    if est_admin and lit.statut == "ouvert":
                        if st.button(t("moderation.resoudre"), key=f"resoudre_{lit.id}"):
                            admin_store = _admin_store_or_error()
                            if admin_store:
                                admin_store.resoudre_litige(lit.id)
                                st.rerun()

        st.markdown(f"**{t('moderation.historique_recent_titre')}**")
        historique = store.get_historique(lieu.id, limite=30)
        if not historique:
            st.caption(t("moderation.aucun_historique"))
        for h in historique:
            role = h.get("contributeur_role") or "?"
            champ = h.get("champ_id") or t("moderation.note_libre_champ")
            statut_contrib = " 🚫" if h.get("contributeur_bloque") else ""
            st.caption(f"{h.get('cree_le', '')} — {role}{statut_contrib} — {champ} : {h.get('valeur')}")


def _construire_carte_annuaire(coords: list, lat_centre: float, lon_centre: float, zoom: int):
    """Construit la carte Folium + le cluster de marqueurs — reconstruite à
    CHAQUE appel, délibérément NON mise en cache malgré le coût (~N
    marqueurs + sérialisation HTML/JS à chaque rerun Streamlit). Un essai de
    cache (@st.cache_resource sur l'objet folium.Map, dans un commit
    précédent) a cassé la carte en production : streamlit_folium mute
    l'objet folium à chaque appel de st_folium() (_get_map_string le dit
    explicitement — "alters the folium structure"), donc réutiliser le MÊME
    objet entre deux appels (y compris avec render=False) produit un JS
    corrompu — vécu en direct : "marker_cluster_xxx is not defined" + "Map
    container is already initialized", page grisée et carte inutilisable au
    moindre rerun (pan, zoom, clic ailleurs sur la page). Un objet frais à
    chaque appel est la seule version qui fonctionne correctement avec cette
    bibliothèque — ne pas réintroduire de cache ici sans un moyen fiable de
    rejouer un rendu déjà sérialisé sans retoucher l'objet folium source."""
    # Folium + Leaflet.markercluster plutôt que pydeck/deck.gl : un vrai
    # cluster à bulle (compteur, se décompose en points individuels au
    # zoom, clic sur une bulle = zoom automatique dessus) n'existe pas
    # dans le catalogue standard de deck.gl — la couche de densité
    # tentée avant (ScreenGridLayer) ne donnait qu'un effet de chaleur,
    # jamais de vrais clusters cliquables. Leaflet.markercluster fait
    # exactement ça nativement, recalculé côté navigateur à chaque pan/
    # zoom, sans aller-retour Streamlit.
    # "OpenStreetMap" (fond par défaut de folium) plutôt que CARTO
    # Positron : CARTO exige désormais une clé API sur toutes ses tuiles
    # (watermark "API KEY REQUIRED" constaté à l'essai, y compris en
    # appelant l'URL de tuile brute hors de toute app) — OSM reste le
    # seul fond gratuit sans clé parmi les choix standards de folium.
    carte = folium.Map(location=[lat_centre, lon_centre], zoom_start=zoom, tiles="OpenStreetMap")
    # Rose-mauve plutôt que l'accent vert habituel de l'app : sur un fond
    # de carte OSM lui-même très vert (espaces naturels, parcs), des
    # marqueurs verts se fondaient dans le décor (signalé peu lisible).
    # icon_create_function personnalise aussi les bulles de cluster —
    # sans lui, Leaflet.markercluster les affiche dans son dégradé vert
    # par défaut, même incohérence.
    TEINTE_CARTE = "#B83280"
    cluster = MarkerCluster(
        options={"maxClusterRadius": 60},
        icon_create_function=f"""
        function(cluster) {{
            return L.divIcon({{
                html: '<div style="background-color:{TEINTE_CARTE}; opacity:0.88; border-radius:50%; '
                    + 'width:36px; height:36px; display:flex; align-items:center; justify-content:center; '
                    + 'color:#fff; font-weight:600; font-family:inherit;">' + cluster.getChildCount() + '</div>',
                className: 'marker-cluster-space2',
                iconSize: L.point(36, 36),
            }});
        }}
        """,
    ).add_to(carte)
    for c in coords:
        folium.CircleMarker(
            location=[c["lat"], c["lon"]],
            radius=6,
            color=TEINTE_CARTE, weight=1, fill=True, fill_color=TEINTE_CARTE, fill_opacity=0.85,
        ).add_to(cluster)
    return carte


def _ouvrir_fiche_si_demandee(store, lieux, est_admin: bool, user_id: str) -> None:
    """Ouvre la fiche d'un lieu si annuaire_open_lieu_id est posé en session
    (clic sur la carte, sur une carte de la grille, ou sélection exacte dans
    la recherche) — factorisé pour être appelé à la fois depuis le fragment
    de la carte (rerun scopé, carte cliquée) et depuis le corps principal de
    la page (rerun complet, grille/recherche)."""
    lieu_id = st.session_state.pop("annuaire_open_lieu_id")
    lieu_ouvert = next((l for l in lieux if l.id == lieu_id), None)
    if lieu_ouvert:
        # Une vraie (ré)ouverture de fiche doit toujours revérifier la
        # synthèse (enrich_lieu compare un hash, donc peu coûteux si rien
        # n'a changé) — vécu : un lieu déjà ouvert une fois dans la
        # session restait figé sur son ancienne synthèse même après un
        # nouvel apport (entretien, document transmis) entre-temps, car
        # _fiche_dialog ne revérifiait plus jamais ce lieu une fois
        # marqué "déjà enrichi" pour toute la session.
        st.session_state.pop("fiche_enrichie_lieu_id", None)
        with st.spinner(t("annuaire.chargement_fiche")):
            fiche = build_fiche_lieu(store, lieu_ouvert)
        _fiche_dialog(store, fiche, est_admin, user_id)


@st.fragment
def _carte_et_fiche_annuaire(store, coords: list, lat_centre: float, lon_centre: float, zoom: int,
                              lieux: list, est_admin: bool, user_id: str) -> None:
    """Carte + ouverture de fiche au clic, dans un st.fragment : sans lui, le
    clic sur un marqueur déclenchait un rerun COMPLET de la page — sur le
    CPU partagé du palier gratuit Streamlit Cloud, ce rerun devait aussi
    reconstruire toute la grille en dessous (jusqu'à ~4000 cartes), rendant
    visible plusieurs secondes durant le voile grisé "app en cours
    d'exécution" de Streamlit sur TOUTE la page à chaque interaction avec la
    carte (signalé : "à chaque mouvement sur la cartographie, tout se
    grise"). st.rerun() appelé ICI (dans un fragment) ne rejoue QUE ce
    fragment par défaut — la grille, les filtres, le titre ne sont plus
    recalculés pour un simple clic sur la carte."""
    debut_carte = time.monotonic()
    carte = _construire_carte_annuaire(coords, lat_centre, lon_centre, zoom)
    _log.info("[annuaire] construction carte (%d marqueurs) : %.2fs", len(coords), time.monotonic() - debut_carte)

    # Même logique de clé versionnée que l'ancienne carte pydeck :
    # reconstruire le composant après chaque clic consommé, sinon
    # recliquer EXACTEMENT le même point ne rouvre plus rien (déjà vécu
    # avec pydeck, voir l'historique de ce fichier) — la cause (un
    # composant qui garde la sélection d'un rerun à l'autre) est
    # générique à ce genre de composant interactif, pas spécifique à
    # pydeck.
    carte_version = st.session_state.get("annuaire_carte_version", 0)
    debut_st_folium = time.monotonic()
    evenement = st_folium(
        carte, height=520, use_container_width=True,
        returned_objects=["last_object_clicked"],
        key=f"annuaire_map_{carte_version}",
    )
    _log.info("[annuaire] st_folium() (composant, %d marqueurs) : %.2fs",
              len(coords), time.monotonic() - debut_st_folium)
    clic = evenement.get("last_object_clicked")
    if clic:
        # Identifie le lieu cliqué par ses coordonnées plutôt que par un
        # id direct : Leaflet ne renvoie que lat/lng au clic, jamais les
        # métadonnées du marqueur. Égalité approchée (6 décimales,
        # ~10cm) pour absorber un éventuel arrondi JS ; au pire le
        # premier lieu trouvé à cette position gagne (coordonnées
        # strictement identiques entre deux lieux : jamais observé).
        lieu_selectionne = next(
            (c for c in coords if round(c["lat"], 6) == round(clic["lat"], 6)
             and round(c["lon"], 6) == round(clic["lng"], 6)),
            None,
        )
        if lieu_selectionne:
            st.session_state["annuaire_carte_version"] = carte_version + 1
            st.session_state["annuaire_open_lieu_id"] = lieu_selectionne["id"]
            st.rerun()

    # Toujours réévalué ici (fragment-scoped OU rerun complet) : couvre à la
    # fois l'ouverture déclenchée par un clic sur la carte ci-dessus et celle
    # déclenchée par la grille/la recherche (rerun complet depuis le corps
    # principal de la page, qui réexécute aussi ce fragment).
    if "annuaire_open_lieu_id" in st.session_state:
        _ouvrir_fiche_si_demandee(store, lieux, est_admin, user_id)


@st.fragment
def _grille_annuaire(store, lieux_affiches: list, derive_par_lieu: dict, lieux: list,
                      est_admin: bool, user_id: str) -> None:
    """Grille des vignettes dans un st.fragment : sans lui, ouvrir la fiche
    d'un lieu (clic sur une vignette) déclenchait un rerun COMPLET de la
    page — recalcul des filtres ET reconstruction de la carte Folium
    (coûteuse, volontairement non mise en cache, voir
    _construire_carte_annuaire) pour un simple clic sur une carte de la
    grille, avec le même voile grisé que le clic sur la carte avant sa
    propre mise en fragment. st.rerun() appelé ICI ne rejoue que ce
    fragment : la carte et les filtres au-dessus ne sont plus recalculés à
    chaque ouverture de fiche depuis la grille."""
    debut_grille = time.monotonic()
    cols_par_ligne = 4
    for i in range(0, len(lieux_affiches), cols_par_ligne):
        cols = st.columns(cols_par_ligne)
        for col, lieu in zip(cols, lieux_affiches[i:i + cols_par_ligne]):
            derive = derive_par_lieu.get(lieu.id)
            donnees = derive.donnees if derive else {}
            with col:
                with st.container(border=True):
                    if derive and derive.photo_url:
                        st.markdown(photo_html(derive.photo_url), unsafe_allow_html=True)
                    else:
                        emoji, couleur = default_visual(lieu.nom, donnees)
                        st.markdown(vignette_html(emoji, couleur), unsafe_allow_html=True)
                    if donnees.get("categories"):
                        st.markdown(category_chips_html(donnees["categories"]), unsafe_allow_html=True)
                    if derive and derive.besoins_mis_en_avant:
                        st.markdown(besoins_chips_html(derive.besoins_mis_en_avant), unsafe_allow_html=True)
                    if st.button(lieu.nom, key=f"open_{lieu.id}", use_container_width=True):
                        st.session_state["annuaire_open_lieu_id"] = lieu.id
                        st.rerun()
                    st.caption(lieu.pays or "—")
    _log.info("[annuaire] rendu grille (%d cartes) : %.2fs", len(lieux_affiches), time.monotonic() - debut_grille)

    # Même logique que dans le fragment de la carte : couvre l'ouverture
    # déclenchée par un clic sur une vignette ci-dessus (rerun scopé à CE
    # fragment, donc à auto-gérer ici plutôt que de compter sur le corps
    # principal de la page qui ne sera pas réexécuté).
    if "annuaire_open_lieu_id" in st.session_state:
        _ouvrir_fiche_si_demandee(store, lieux, est_admin, user_id)


def annuaire_tab(store, est_admin: bool, user_id: str):
    debut_page = time.monotonic()
    st.title(t("lieux_hybrides.title"))
    st.caption(t("lieux_hybrides.caption"))
    # Grille et carte : list_tiers_lieux + un batch de lieu_derive (2
    # requêtes), PAS de build_annuaire/build_fiche_lieu (qui ajoutait 2
    # requêtes par lieu, pour des réponses brutes/témoignages qui ne sont
    # utiles que dans la fiche d'UN lieu ouvert — calculée séparément, plus
    # bas, pour le lieu réellement ouvert dans le popup). Mis en cache 2 min
    # via donnees_annuaire() (src/donnees_observatoire.py) : sans lui, CHAQUE
    # interaction (recherche, filtre, ouverture de fiche) relançait ces deux
    # requêtes, pas seulement un vrai rechargement de page — mesuré à
    # 10-15s par clic en production une fois la base à ~4000 lieux.
    # Ordre alphabétique par défaut plutôt que l'ordre d'insertion en base,
    # peu significatif pour qui parcourt la liste.
    debut_donnees = time.monotonic()
    lieux, derive_par_lieu = donnees_annuaire()
    _log.info("[annuaire] donnees_annuaire() (%d lieux, cache_data) : %.2fs",
              len(lieux), time.monotonic() - debut_donnees)
    lieux = sorted(lieux, key=lambda l: l.nom.lower())
    if not lieux:
        st.info(t("annuaire.aucun_lieu"))
        return

    # Recherche et filtres calculés AVANT la carte : elle doit refléter les
    # mêmes lieux que la grille affichée plus bas, pas systématiquement tous
    # les lieux recensés — sans ça, filtrer par pays ne faisait rien à la
    # carte alors que la grille en dessous, elle, se filtrait bien (signalé
    # comme un bug : "si on filtre sur un pays, la carte ne s'adapte pas").
    # Champ texte, recherche côté serveur (src/recherche_lieux.py) : nom,
    # commune, code postal, région, pays, sans tenir compte des accents ni de
    # la casse, tolérante aux fautes de frappe. Remplace un selectbox
    # « accept_new_options » dont le filtre (navigateur, sensible aux accents,
    # par lettres dans l'ordre) retenait à l'Entrée la première suggestion
    # venue : « Liège » ouvrait « Fab Lab Sud31-Val d'Ariège », et une ville ou
    # une région ne filtrait jamais rien.
    recherche = st.text_input(
        "Rechercher", key="annuaire_recherche", placeholder=t("annuaire.rechercher_placeholder"),
        label_visibility="collapsed",
    ) or ""
    col_pays, col_region, col_categories = st.columns(3)
    with col_pays:
        options_pays = sorted({l.pays for l in lieux if l.pays})
        filtre_pays = st.multiselect(t("annuaire.filtre_pays"), options=options_pays)
    with col_region:
        options_region = sorted({l.region for l in lieux if l.region})
        filtre_region = st.multiselect(t("annuaire.filtre_region"), options=options_region)
    with col_categories:
        filtre_categories = st.multiselect(t("annuaire.filtre_categorie"), options=CATEGORIES_POSSIBLES,
                                            format_func=t_categorie)

    # Taper le nom EXACT d'un lieu (accents et casse ignorés) ouvre
    # directement sa fiche, sans devoir ensuite cliquer le lieu dans la
    # grille. Garde-fou sur "annuaire_derniere_recherche_ouverte" : sans lui,
    # la fiche se rouvrirait à CHAQUE rerun tant que ce nom reste dans le
    # champ (impossible de la refermer).
    if recherche.strip() and st.session_state.get("annuaire_derniere_recherche_ouverte") != recherche:
        lieu_exact = lieu_au_nom_exact(lieux, recherche)
        if lieu_exact:
            st.session_state["annuaire_derniere_recherche_ouverte"] = recherche
            st.session_state["annuaire_open_lieu_id"] = lieu_exact.id
            st.rerun()

    lieux_affiches = lieux
    recherche_approchee = False
    if recherche.strip():
        lieux_affiches, recherche_approchee = rechercher_lieux(lieux_affiches, recherche)
    if filtre_pays:
        lieux_affiches = [l for l in lieux_affiches if l.pays in filtre_pays]
    if filtre_region:
        lieux_affiches = [l for l in lieux_affiches if l.region in filtre_region]
    if filtre_categories:
        lieux_affiches = [
            l for l in lieux_affiches
            if (lambda d: d and set(d.donnees.get("categories") or []) & set(filtre_categories))(
                derive_par_lieu.get(l.id)
            )
        ]
    if recherche_approchee and lieux_affiches:
        st.caption(t("annuaire.recherche_approchee", recherche=recherche.strip()))
    st.caption(t("annuaire.lieux_affiches", n=len(lieux_affiches)))

    coords = lieux_avec_coordonnees(lieux_affiches)
    if coords:
        # Centre/zoom calculés sur le sous-ensemble France/Belgique/Suisse
        # plutôt que sur TOUS les points affichés : avec quelques lieux hors
        # de cette zone (un lieu isolé en Scandinavie ou dans les Balkans
        # suffit), la vue par défaut dézoomait sur toute l'Europe au lieu de
        # rester centrée sur le cœur réel du réseau — repéré sur capture
        # d'écran (bulle à l'échelle de l'Europe entière). Ces lieux hors
        # zone restent affichés sur la carte, juste exclus du calcul du
        # cadrage par défaut. Repli sur tous les points si le filtre actif
        # ne laisse justement aucun lieu dans cette zone (ex. filtre pays
        # explicite sur un autre pays).
        BOITE_FR_BE_CH = {"lat_min": 41.2, "lat_max": 51.6, "lon_min": -5.3, "lon_max": 10.6}
        coords_cadrage = [
            c for c in coords
            if BOITE_FR_BE_CH["lat_min"] <= c["lat"] <= BOITE_FR_BE_CH["lat_max"]
            and BOITE_FR_BE_CH["lon_min"] <= c["lon"] <= BOITE_FR_BE_CH["lon_max"]
        ] or coords
        lats = [c["lat"] for c in coords_cadrage]
        lons = [c["lon"] for c in coords_cadrage]
        lat_centre = sum(lats) / len(lats)
        lon_centre = sum(lons) / len(lons)
        # Zoom calé sur l'étendue réelle des lieux plutôt qu'une valeur fixe
        # (vue par défaut trop large ou trop resserrée selon les données) :
        # formule standard "fit bounds" (256px = 360° au niveau 0), avec une
        # marge de 30% pour ne pas coller les points au bord de la carte.
        etendue = max(max(lats) - min(lats), max(lons) - min(lons), 0.02)
        zoom = max(3, min(round(math.log2(757 / etendue)), 14))

        _carte_et_fiche_annuaire(store, coords, lat_centre, lon_centre, zoom, lieux, est_admin, user_id)
    elif "annuaire_open_lieu_id" in st.session_state:
        # Pas de lieu géolocalisé affiché (coords vide) : la fiche demandée
        # depuis la grille ou la recherche doit quand même s'ouvrir — repris
        # hors fragment, identique à la branche correspondante ci-dessous.
        _ouvrir_fiche_si_demandee(store, lieux, est_admin, user_id)

    _grille_annuaire(store, lieux_affiches, derive_par_lieu, lieux, est_admin, user_id)
    _log.info("[annuaire] page complète (%d lieux affichés) : %.2fs",
              len(lieux_affiches), time.monotonic() - debut_page)


def _est_steward_ou_admin(store, lieu_id: str, user_id: str, est_admin: bool) -> bool:
    """Un admin peut toujours curer n'importe quel lieu ; un steward/fondateur/
    équipe (ROLES_INTERNES) ne peut curer QUE les lieux dont il est
    contributeur — évite qu'un simple usager connecté puisse changer les
    besoins mis en avant d'un lieu qui n'est pas le sien."""
    if est_admin:
        return True
    contributeurs = store.list_contributeurs(lieu_id)
    return any(c.user_id == user_id and c.role in ROLES_INTERNES and not c.bloque for c in contributeurs)


def _besoins_mis_en_avant_form(store, lieu, derive) -> None:
    """Le steward (ou un admin) choisit, parmi les besoins déclarés à
    l'entretien ("Rendre visibles vos besoins actuels" → types_soutien_
    souhaites), lesquels mettre en avant publiquement sur la fiche du lieu
    (Annuaire) et dans le Portfolio — la liste brute déclarée peut être
    longue et pas destinée telle quelle à un affichage public."""
    st.markdown(f"**{t('besoins.titre')}**")
    answers = store.get_answers(lieu.id)
    besoins_declares = answers.get("types_soutien_souhaites") or []
    if not besoins_declares:
        st.caption(t("besoins.aucun_declare"))
        return
    st.caption(t("besoins.cocher_afficher"))
    with st.form(f"besoins_avant_{lieu.id}"):
        choix = st.multiselect(
            t("besoins.a_mettre_en_avant"), options=besoins_declares,
            default=[b for b in (derive.besoins_mis_en_avant or []) if b in besoins_declares],
        )
        if st.form_submit_button(t("fiche_dialog.enregistrer")):
            store.update_besoins_mis_en_avant(lieu.id, choix)
            st.success(t("besoins.mis_a_jour"))
            st.rerun()


def _admin_portfolio_form(store, lieu, derive) -> None:
    st.markdown(f"**{t('portfolio_admin.titre')}**")
    if derive is None:
        st.caption(t("portfolio_admin.synthese_requise"))
        return

    # Case à cocher hors formulaire, sauvegardée immédiatement via on_change —
    # dans un st.form, elle restait sans effet tant que le bouton "Enregistrer"
    # n'était pas cliqué séparément (facile à manquer, et c'est bien ce qui
    # s'est produit en pratique : aucun lieu n'avait jamais inclus_portfolio à
    # true en base malgré des cases cochées). L'inclusion est un simple
    # bascule ; seul le texte de campagne, plus long à saisir, garde un
    # formulaire pour éviter un rerun à chaque frappe.
    def _bascule_inclusion() -> None:
        cle = f"portfolio_inclus_{lieu.id}"
        nouvel_etat = st.session_state[cle]
        admin_store = _admin_store_or_error()
        if admin_store is None:
            # Écriture impossible (SUPABASE_SERVICE_KEY manquant) : on annule
            # visuellement la case plutôt que de la laisser cochée sans rien
            # avoir sauvegardé — une case cochée à tort qui semble "prise en
            # compte" est exactement ce qui a masqué ce bug en production.
            st.session_state[cle] = not nouvel_etat
            return
        admin_store.update_portfolio_entry(
            lieu.id, nouvel_etat, derive.campagne_texte, derive.campagne_objectif, derive.campagne_contact,
        )

    st.checkbox(
        t("portfolio_admin.inclure"), value=bool(derive.inclus_portfolio),
        key=f"portfolio_inclus_{lieu.id}", on_change=_bascule_inclusion,
        help=t("portfolio_admin.inclure_help"),
    )

    with st.form(f"portfolio_campagne_{lieu.id}"):
        campagne_texte = st.text_area(t("portfolio_admin.texte_campagne"),
                                       value=derive.campagne_texte or "")
        col1, col2 = st.columns(2)
        with col1:
            campagne_objectif = st.text_input(t("portfolio_admin.objectif"),
                                                value=derive.campagne_objectif or "")
        with col2:
            campagne_contact = st.text_input(t("portfolio_admin.contact"), value=derive.campagne_contact or "")
        if st.form_submit_button(t("portfolio_admin.enregistrer_campagne")):
            admin_store = _admin_store_or_error()
            if admin_store:
                admin_store.update_portfolio_entry(
                    lieu.id, bool(derive.inclus_portfolio), campagne_texte or None,
                    campagne_objectif or None, campagne_contact or None,
                )
                st.success(t("portfolio_admin.campagne_maj"))
                st.rerun()


def _message_resultat_extraction(resultat: dict) -> str:
    morceaux = []
    if resultat["proposes"]:
        morceaux.append(f"{resultat['proposes']} nouveau(x) lieu(x) candidat(s)")
    if resultat["infos_existantes"]:
        morceaux.append(f"{resultat['infos_existantes']} info(s) complémentaire(s) pour des lieux déjà recensés")
    message = " et ".join(morceaux) if morceaux else "Aucun lieu nommé identifié dans ce document"
    if resultat["doublons_ecartes"]:
        message += f" ({resultat['doublons_ecartes']} répétition(s) dans la réponse écartée(s))"
    if resultat.get("tronque"):
        message += " — document tronqué : trop long pour être analysé en entier"
    if resultat.get("reponse_tronquee"):
        message += (" — le document en contient sans doute d'autres, non repérés cette fois (réponse du "
                    "modèle trop longue pour tenir en un seul passage)")
    return message


def _condition_text(condition) -> str | None:
    if condition is None:
        return None
    op_labels = {"eq": "=", "ne": "≠", "in": "∈", "contains": "contient", "truthy": "renseigné"}
    label = op_labels.get(condition.operator, condition.operator)
    if condition.operator == "truthy":
        return f"{condition.field_id} {label}"
    return f"{condition.field_id} {label} {condition.value!r}"


def _options_question(champ_id: str) -> Optional[str]:
    """Choix d'une question à choix unique/multiple, formatés pour l'export
    — None pour tout autre type de champ (texte, nombre...) ou un champ
    "libre::" (hors schéma, jamais de choix prédéfinis)."""
    if champ_id.startswith("libre::"):
        return None
    f = get_field(champ_id)
    if f is None or f.type not in (FieldType.SINGLE_CHOICE, FieldType.MULTI_CHOICE):
        return None
    options = f.resolved_options(None)
    if not options:
        return None
    precision = "plusieurs réponses possibles" if f.type == FieldType.MULTI_CHOICE else "une seule réponse"
    return f"Choix ({precision}) : " + " · ".join(options)


def _bouton_dossier_entretien(store, state: dict, session_key: str, campagne_id: str) -> None:
    """« Préparer notre dossier (PDF) » pendant une campagne : généré à la
    demande (pas à chaque message de l'entretien), puis proposé au
    téléchargement tant que rien n'a été répondu depuis — un PDF préparé
    avant les dernières réponses n'est plus proposé, il faut le refaire."""
    from src.export_dossier import dossier_campagne_pdf, libelle, nom_fichier

    cle = f"{session_key}::dossier_pdf"
    repondus = (state.get("completion") or {}).get("repondus")
    if st.button(libelle("preparer"), key=f"{cle}::btn", use_container_width=True, help=libelle("aide")):
        campagne = next((c for c in store.get_active_campagnes_prioritaires() if c.id == campagne_id), None)
        if campagne is not None:
            with st.spinner("…"):
                st.session_state[cle] = (repondus, nom_fichier(state["nom_lieu"], campagne),
                                         dossier_campagne_pdf(store, state["tiers_lieu_id"], state["nom_lieu"],
                                                              campagne))
    pret = st.session_state.get(cle)
    if pret and pret[0] == repondus:
        st.download_button(libelle("telecharger"), data=pret[2], file_name=pret[1], mime="application/pdf",
                           key=f"{cle}::dl", use_container_width=True)


def _dossier_lieu_admin(admin_store, campagne) -> None:
    """Dossier PDF d'UN lieu répondant à cette campagne, depuis l'administration
    — pour un lieu qui demande son dossier sans être dans l'entretien."""
    from src.export_dossier import dossier_campagne_pdf, nom_fichier

    ids = {tlid for tlid, _ in admin_store.get_repondants_campagne(campagne.id)}
    if not ids:
        return
    noms = {l.id: l.nom for l in admin_store.list_tiers_lieux() if l.id in ids}
    cle = f"dossier_admin::{campagne.id}"
    col_choix, col_btn = st.columns([3, 1], vertical_alignment="bottom")
    with col_choix:
        lieu_id = st.selectbox("Dossier PDF d'un lieu", options=sorted(noms, key=lambda i: noms[i].lower()),
                               format_func=noms.get, index=None, placeholder="Choisir un lieu…",
                               key=f"{cle}::lieu")
    with col_btn:
        if st.button("Préparer le PDF", key=f"{cle}::btn", disabled=lieu_id is None, use_container_width=True):
            with st.spinner("…"):
                st.session_state[cle] = (lieu_id, nom_fichier(noms[lieu_id], campagne),
                                         dossier_campagne_pdf(admin_store, lieu_id, noms[lieu_id], campagne))
    pret = st.session_state.get(cle)
    if pret and pret[0] == lieu_id:
        st.download_button(f"Télécharger le dossier de {noms[lieu_id]}", data=pret[2], file_name=pret[1],
                           mime="application/pdf", key=f"{cle}::dl")


def _export_campagne_pdf(campagne) -> bytes:
    """Export PDF d'une campagne prioritaire : intro et clôture EXACTEMENT
    telles que l'agent les restitue (mêmes fonctions/constantes que
    collecte_tools.py, jamais une reformulation), la liste ordonnée des
    questions avec leurs choix quand il y en a — utile pour relire/partager
    le contenu d'une campagne sans ouvrir un entretien de bout en bout.
    reportlab plutôt que weasyprint : pur Python, sans dépendance système
    (libpango/cairo) que Streamlit Cloud n'a pas forcément."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import cm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    # Même palette que le thème clair de l'app (voir src/theme.py), pour que
    # l'export ne jure pas visuellement avec le reste du produit.
    ENCRE = colors.HexColor("#122016")
    ATTENUE = colors.HexColor("#4B5D50")
    ACCENT = colors.HexColor("#1FA555")
    FOND_CLOTURE = colors.HexColor("#EAF0E4")

    style_titre = ParagraphStyle("titre", fontName="Helvetica-Bold", fontSize=20, leading=24,
                                  textColor=ENCRE, spaceAfter=4)
    style_fenetre = ParagraphStyle("fenetre", fontName="Helvetica", fontSize=9.5, leading=13,
                                    textColor=ATTENUE, spaceAfter=14)
    style_eyebrow = ParagraphStyle("eyebrow", fontName="Helvetica-Bold", fontSize=9.5, leading=12,
                                    textColor=ACCENT, spaceBefore=16, spaceAfter=6)
    style_corps = ParagraphStyle("corps", fontName="Helvetica", fontSize=10.5, leading=15.5, textColor=ENCRE)
    style_question = ParagraphStyle("question", fontName="Helvetica-Bold", fontSize=11, leading=15,
                                     textColor=ENCRE, spaceBefore=9)
    style_choix = ParagraphStyle("choix", fontName="Helvetica-Oblique", fontSize=9, leading=13,
                                  textColor=ATTENUE, leftIndent=14, spaceAfter=2)
    style_cloture = ParagraphStyle("cloture", fontName="Helvetica", fontSize=10.5, leading=15.5, textColor=ENCRE)

    elements = [
        Paragraph(campagne.titre, style_titre),
        Paragraph(f"Fenêtre : {campagne.date_debut[:10]} → {campagne.date_fin[:10]}", style_fenetre),
        Table([[""]], colWidths=[17 * cm], rowHeights=[2],
              style=TableStyle([("BACKGROUND", (0, 0), (-1, -1), ACCENT)])),
        Paragraph("INTRODUCTION", style_eyebrow),
        Paragraph("Campagne en cours : " + texte_intro_campagne(campagne), style_corps),
        Paragraph("QUESTIONS", style_eyebrow),
    ]
    for i, cid in enumerate(campagne.champ_ids, start=1):
        elements.append(Paragraph(f"{i}. {field_label(cid)}", style_question))
        options = _options_question(cid)
        if options:
            elements.append(Paragraph(options, style_choix))
    elements += [
        Paragraph("CLÔTURE", style_eyebrow),
        Table(
            [[Paragraph((campagne.message_cloture or MESSAGE_CLOTURE_GENERIQUE) + CODA_CLOTURE_CAMPAGNE,
                        style_cloture)]],
            colWidths=[17 * cm],
            style=TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), FOND_CLOTURE),
                ("LEFTPADDING", (0, 0), (-1, -1), 12), ("RIGHTPADDING", (0, 0), (-1, -1), 12),
                ("TOPPADDING", (0, 0), (-1, -1), 10), ("BOTTOMPADDING", (0, 0), (-1, -1), 10),
            ]),
        ),
    ]

    tampon = io.BytesIO()
    SimpleDocTemplate(
        tampon, pagesize=A4,
        leftMargin=2 * cm, rightMargin=2 * cm, topMargin=2 * cm, bottomMargin=2 * cm,
        title=campagne.titre,
    ).build(elements)
    return tampon.getvalue()


def _tableau_repondants_campagne(admin_store, champ_ids: list, vue_partenaire: bool = False,
                                 nom_fichier: str = "repondants_campagne.xlsx",
                                 campagne_id: Optional[str] = None) -> None:
    """Tableau des répondants à une campagne prioritaire (email, lieu, rôle,
    et leurs réponses aux champs de la campagne) — tous lieux confondus,
    puisqu'une campagne prioritaire n'est pas limitée à un seul lieu.

    `vue_partenaire=True` (page ?partenaire=<code>, lecteurs externes à l'équipe) :
    réponses marquées confidentielles écartées, contributeurs bloqués
    (modération) écartés, et pas de colonne « Email » du compte de connexion
    — le partenaire voit le contact que le répondant a lui-même donné dans
    la campagne (champ `contact`), pas l'identifiant de son compte Space2."""
    champs_schema = [cid for cid in champ_ids if not cid.startswith("libre::")]
    champs_libres = [cid for cid in champ_ids if cid.startswith("libre::")]
    if champs_libres and not vue_partenaire:
        st.caption(
            "Questions libres collées dans cette campagne (réponses visibles par lieu dans "
            "« Données brutes » ci-dessous, pas dans ce tableau) : "
            + " · ".join(field_label(cid) for cid in champs_libres)
        )

    lignes = (admin_store.get_reponses_pour_champs(champs_schema, exclure_confidentiel=vue_partenaire)
              if champs_schema else [])
    if not lignes:
        st.caption("Aucune réponse pour l'instant.")
        return

    # Regroupe par (lieu, contributeur) : plusieurs lignes brutes (une par
    # champ) deviennent une seule ligne de tableau avec une colonne par champ.
    par_repondant: dict = {}
    # Regroupe aussi par LIEU seul (tous contributeurs confondus, imports
    # inclus) : un champ de la campagne déjà connu via un import (pays,
    # adresse, statut juridique...) n'est jamais reproposé au répondant (voir
    # CollecteToolHandler.get_current_section) — sans ce repli, sa ligne du
    # tableau afficherait "—" pour ces champs alors que la valeur est bel et
    # bien connue pour son lieu, juste enregistrée sous un autre contributeur.
    par_lieu: dict = {}
    for l in lignes:
        cle = (l["tiers_lieu_id"], l["contributeur_id"])
        par_repondant.setdefault(cle, {})[l["champ_id"]] = l["valeur"]
        par_lieu.setdefault(l["tiers_lieu_id"], {}).setdefault(l["champ_id"], l["valeur"])

    # Une campagne réutilise souvent des champs déjà répondus ailleurs (pays,
    # region, adresse, activités, surface...) — un lieu importé en masse
    # (BDTFL, CommunECter...) les a donc déjà sans avoir jamais touché à
    # cette campagne. Filtre d'engagement d'abord, SANS appel réseau (au
    # moins 3 champs de LA campagne répondus, ou une réponse positive
    # explicite comme "Oui" à la disponibilité) — vécu : résoudre les
    # contributeurs de CHAQUE lieu apparaissant dans les réponses (y compris
    # tout le bruit des imports en masse) avant de filtrer déclenchait des
    # milliers d'appels individuels à list_contributeurs() et bloquait la
    # page admin. Filtrer ici réduit drastiquement le nombre de lieux à
    # résoudre ensuite (la plupart du bruit n'a qu'1-2 champs en commun).
    def _positive(valeur) -> bool:
        if valeur is True:
            return True
        return isinstance(valeur, str) and valeur.strip().lower().startswith("oui")

    if campagne_id:
        # Critère strict (admin et partenaire) : seuls ceux qui ont réellement
        # répondu DANS cette campagne (reponses.campagne_id) — sans lui,
        # l'Autodiagnostic affichait avant même son ouverture les répondants
        # KA122 (pays, statut, contact... sont communs aux deux campagnes).
        # Le filtre heuristique ci-dessous ne sert plus qu'en repli, sans
        # campagne précise.
        repondants = admin_store.get_repondants_campagne(campagne_id)
        par_repondant = {cle: reponses for cle, reponses in par_repondant.items() if cle in repondants}
    else:
        par_repondant = {
            cle: reponses for cle, reponses in par_repondant.items()
            if len(reponses) >= 3 or any(_positive(v) for v in reponses.values())
        }
    if not par_repondant:
        if campagne_id:
            st.caption("Aucun répondant pour l'instant.")
            return
        st.caption("Aucun répondant suffisamment engagé pour l'instant "
                    "(réponses isolées à des champs partagés avec d'autres imports, écartées).")
        return

    tiers_lieu_ids = list({tlid for tlid, _ in par_repondant})
    noms_lieux = {l.id: l.nom for l in admin_store.list_tiers_lieux() if l.id in tiers_lieu_ids}

    # Groupé (un aller-retour, pas un par lieu) — voir get_contributeurs_batch.
    contributeurs_par_lieu: dict = {}
    for liste in admin_store.get_contributeurs_batch(tiers_lieu_ids).values():
        for c in liste:
            contributeurs_par_lieu[c.id] = c

    user_ids = {c.user_id for c in contributeurs_par_lieu.values()}
    emails = admin_store.map_user_emails(list(user_ids))

    # Dernier filtre, sur l'email cette fois : jamais un compte de service
    # d'import, reconnaissable à son domaine fixe (voir
    # get_or_create_service_user) — un import n'est pas "un répondant",
    # même s'il franchit par coïncidence le seuil de 3 champs ci-dessus.
    from src.db.migrate_sqlite_to_supabase import SERVICE_ACCOUNTS_EMAIL_DOMAIN

    from src.questionnaire.export import colonnes_par_option

    lignes_tableau = []
    # Même contenu, mais chaque choix multiple éclaté en une colonne par
    # option — seconde feuille de l'export Excel, pour l'analyse.
    lignes_detail = []
    for (tlid, cid), reponses in par_repondant.items():
        contributeur = contributeurs_par_lieu.get(cid)
        email = emails.get(contributeur.user_id, "—") if contributeur else "—"
        if email.endswith(f"@{SERVICE_ACCOUNTS_EMAIL_DOMAIN}"):
            continue
        if vue_partenaire and (contributeur is None or contributeur.bloque):
            continue
        ligne = {
            "Lieu": noms_lieux.get(tlid, "—"),
            "Rôle": ROLE_LABELS.get(contributeur.role, contributeur.role) if contributeur else "—",
        }
        if not vue_partenaire:
            ligne["Email"] = email
        ligne_detail = dict(ligne)
        for champ_id in champs_schema:
            valeur = reponses.get(champ_id)
            if valeur is None:
                valeur = par_lieu.get(tlid, {}).get(champ_id)
            # Toujours du texte : une colonne mêlant nombres (2019) et texte
            # ("2019-2020") faisait échouer la sérialisation Arrow du tableau.
            if isinstance(valeur, bool):
                texte = "Oui" if valeur else "Non"
            elif isinstance(valeur, list):
                texte = ", ".join(map(str, valeur)) or "—"
            else:
                texte = str(valeur) if valeur not in (None, "") else "—"
            ligne[field_label(champ_id)] = texte
            eclatees = colonnes_par_option(champ_id, valeur)
            if eclatees is None:
                ligne_detail[field_label(champ_id)] = texte
            else:
                ligne_detail.update(eclatees)
        lignes_tableau.append(ligne)
        lignes_detail.append(ligne_detail)

    if not lignes_tableau:
        if campagne_id:
            st.caption("Aucun répondant pour l'instant.")
            return
        st.caption("Aucun répondant suffisamment engagé pour l'instant "
                    "(réponses isolées ou comptes d'import, écartés).")
        return

    df_repondants = pd.DataFrame(lignes_tableau)
    if vue_partenaire:
        st.caption(f"{len(df_repondants)} répondant(s)")
    st.dataframe(df_repondants, use_container_width=True, hide_index=True)

    tampon = io.BytesIO()
    with pd.ExcelWriter(tampon, engine="openpyxl") as writer:
        df_repondants.to_excel(writer, index=False, sheet_name="Répondants")
        pd.DataFrame(lignes_detail).to_excel(writer, index=False, sheet_name="Une colonne par choix")
    st.download_button(
        "Exporter en .xlsx", data=tampon.getvalue(),
        file_name=nom_fichier,
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        # Clé propre à chaque campagne : sans elle, deux campagnes listées
        # dans Administration produisaient deux boutons identiques (même
        # libellé, même nom de fichier) → StreamlitDuplicateElementId.
        key=f"export_repondants_{campagne_id or nom_fichier}_{'p' if vue_partenaire else 'a'}",
    )


def _formulaire_acces_partenaires(admin_store, campagne) -> None:
    """Liste des emails partenaires autorisés à consulter CETTE campagne sur
    la page ?partenaire=<code> (questions + répondants + données, sans menu).
    Seul un admin y accède (page Administration) ; un email mal formé est
    signalé et jamais enregistré."""
    lien = f"{URL_BASE_APP}/?partenaire={campagne.code or campagne.id}"
    st.caption(f"Page partenaire : `{lien}` — la personne se connecte avec un code reçu sur son "
               "email ; seuls les emails listés ci-dessous y ont accès. Réponses confidentielles "
               "et email de compte des répondants ne sont jamais montrés.")
    actuels = admin_store.list_acces_partenaires(campagne.id)
    with st.form(f"acces_partenaires_{campagne.id}"):
        saisie = st.text_area(
            "Emails autorisés (un par ligne)", value="\n".join(actuels), height=120,
            key=f"acces_partenaires_saisie_{campagne.id}",
        )
        if st.form_submit_button("Enregistrer les accès"):
            from src.acces_partenaires import parser_emails

            valides, invalides = parser_emails(saisie)
            if invalides:
                st.error("Adresse(s) invalide(s), rien n'a été enregistré : " + ", ".join(invalides))
                return
            try:
                admin_store.set_acces_partenaires(campagne.id, valides)
            except RuntimeError as exc:
                st.error(str(exc))
                return
            st.success(f"{len(valides)} accès enregistré(s).")
            st.rerun()


def administration_tab(store, user_id: str) -> None:
    st.subheader("Administration")
    admin_store = _admin_store_or_error()
    if admin_store is None:
        return

    with st.expander("Comptes administrateurs", expanded=False):
        # list_admin_emails() appelle l'API Admin Auth de Supabase
        # (auth.admin.list_users()), qui exige la clé service_role — jamais
        # disponible sur `store` (RLS-scoped), d'où "User not allowed" si on
        # l'appelle dessus par erreur.
        emails = admin_store.list_admin_emails()
        st.write(", ".join(emails) if emails else "Aucun admin listé.")
        with st.form("add_admin_form", clear_on_submit=True):
            nouvel_email = st.text_input("Email à promouvoir administrateur")
            if st.form_submit_button("Ajouter"):
                if admin_store.add_admin_by_email(nouvel_email.strip()):
                    st.success(f"{nouvel_email} est désormais administrateur.")
                    st.rerun()
                else:
                    st.error("Aucun compte trouvé avec cet email (l'utilisateur doit s'être déjà connecté "
                              "au moins une fois).")

    with st.expander("Utilisateurs", expanded=False):
        st.caption("Tous les comptes connus, du plus récemment connecté au plus ancien "
                    "(jamais connecté en dernier) — inclut les comptes de service (imports, "
                    "crawl), signalés comme tels plutôt qu'omis.")
        utilisateurs = admin_store.list_users_with_last_login()
        if not utilisateurs:
            st.caption("Aucun utilisateur à afficher.")
        else:
            lignes = [{
                "Email": u["email"],
                "Dernière connexion": (u["derniere_connexion"] or "Jamais")[:19],
                "Créé le": (u["cree_le"] or "")[:19],
                "Admin": "✅" if u["admin"] else "",
                "Compte de service": "🤖" if u["compte_service"] else "",
            } for u in utilisateurs]
            st.dataframe(pd.DataFrame(lignes), use_container_width=True, hide_index=True)

    with st.expander("Usage & coûts (par utilisateur)", expanded=False):
        st.caption(
            "Appels LLM (entretien, Bibliothèque) attribués à la personne qui les a "
            "déclenchés — les tâches de fond (imports, crawl, enrichissement automatique) "
            "n'ont pas d'utilisateur attribuable et n'apparaissent jamais ici. Vue de suivi "
            "seulement : rien n'est limité ni bloqué automatiquement."
        )
        periode_label = st.radio(
            "Période", ["7 derniers jours", "30 derniers jours", "90 derniers jours", "Tout l'historique"],
            index=1, horizontal=True, key="admin_usage_periode",
        )
        jours_par_periode = {"7 derniers jours": 7, "30 derniers jours": 30, "90 derniers jours": 90}
        jours = jours_par_periode.get(periode_label)
        depuis = (datetime.now(timezone.utc) - timedelta(days=jours)).isoformat() if jours else None

        usage = admin_store.get_usage_par_utilisateur(depuis)
        if not usage:
            st.caption("Aucun usage journalisé pour cette période.")
        else:
            emails = admin_store.map_user_emails([u["user_id"] for u in usage])
            # Même filtre que la table des répondants de campagne ci-dessus :
            # un compte de service (import en masse, crawl) n'est pas "un
            # utilisateur" à suivre ici, même s'il apparaissait par erreur.
            from src.db.migrate_sqlite_to_supabase import SERVICE_ACCOUNTS_EMAIL_DOMAIN

            lignes_usage = []
            for u in usage:
                email = emails.get(u["user_id"], u["user_id"])
                if email.endswith(f"@{SERVICE_ACCOUNTS_EMAIL_DOMAIN}"):
                    continue
                lignes_usage.append({
                    "Email": email,
                    "Appels": u["nb_appels"],
                    "Tokens entrée": u["tokens_in"],
                    "Tokens sortie": u["tokens_out"],
                    "Coût estimé ($)": round(u["cout_total"], 4),
                })
            if not lignes_usage:
                st.caption("Aucun usage journalisé pour cette période (hors comptes de service).")
            else:
                st.dataframe(pd.DataFrame(lignes_usage), use_container_width=True, hide_index=True)
                st.caption(f"Coût total estimé sur la période : ${sum(l['Coût estimé ($)'] for l in lignes_usage):.4f}")

    with st.expander("Lieux (éditer ou supprimer)", expanded=False):
        st.caption(
            "Corriger le nom, le pays ou la région d'un lieu, ou le supprimer définitivement avec "
            "tout ce qui lui est rattaché (réponses, notes, sessions, synthèse) — irréversible."
        )
        tous_les_lieux_gestion = sorted(store.list_tiers_lieux(), key=lambda l: l.nom.lower())
        if not tous_les_lieux_gestion:
            st.caption("Aucun lieu recensé pour l'instant.")
        else:
            lieu_gestion_nom = st.selectbox(
                "Lieu", options=[l.nom for l in tous_les_lieux_gestion], key="admin_gestion_lieu",
            )
            lieu_gestion = next(l for l in tous_les_lieux_gestion if l.nom == lieu_gestion_nom)

            with st.form(f"edit_lieu_form_{lieu_gestion.id}"):
                nouveau_nom = st.text_input("Nom", value=lieu_gestion.nom)
                nouveau_pays = st.text_input("Pays", value=lieu_gestion.pays or "")
                nouvelle_region = st.text_input("Région", value=lieu_gestion.region or "")
                if st.form_submit_button("Enregistrer les modifications"):
                    admin_store.update_tiers_lieu(
                        lieu_gestion.id, nom=nouveau_nom.strip(),
                        pays=nouveau_pays.strip() or None, region=nouvelle_region.strip() or None,
                    )
                    invalider_annuaire()
                    st.success("Lieu mis à jour.")
                    st.rerun()

            st.divider()
            cle_confirmation = f"confirmer_suppression_lieu_{lieu_gestion.id}"
            if not st.session_state.get(cle_confirmation):
                if st.button("🗑️ Supprimer ce lieu", key=f"suppr_lieu_btn_{lieu_gestion.id}"):
                    st.session_state[cle_confirmation] = True
                    st.rerun()
            else:
                st.warning(
                    f"Supprimer définitivement « {lieu_gestion.nom} » et toutes ses données "
                    "(réponses, notes, sessions, synthèse) ? Cette action est irréversible."
                )
                col_confirmer, col_annuler_suppr = st.columns(2)
                with col_confirmer:
                    if st.button("Oui, supprimer définitivement", key=f"suppr_lieu_ok_{lieu_gestion.id}",
                                 type="primary", use_container_width=True):
                        admin_store.delete_tiers_lieu(lieu_gestion.id)
                        invalider_annuaire()
                        st.session_state.pop(cle_confirmation, None)
                        st.success(f"« {lieu_gestion.nom} » supprimé.")
                        st.rerun()
                with col_annuler_suppr:
                    if st.button("Annuler", key=f"suppr_lieu_annuler_{lieu_gestion.id}",
                                 use_container_width=True):
                        st.session_state.pop(cle_confirmation, None)
                        st.rerun()

    with st.expander("Campagnes prioritaires (recensement ciblé)", expanded=False):
        st.caption("Pendant leur fenêtre active, les champs listés sont proposés en priorité dans "
                    "l'entretien, avant la suite normale du questionnaire.")
        # Lien direct vers l'entretien général (pas une campagne précise) :
        # même traitement "arrivée directe" (colonne de gauche masquée,
        # habillage dédié) que les liens de campagne ci-dessous — voir
        # _mode_entree_directe_actif/_hero_entree_directe.
        st.caption(f"Lien direct (entretien général) : `{URL_BASE_APP}/entretien?entretien=general`")
        campagnes = store.list_campagnes_prioritaires()
        if campagnes:
            for c in campagnes:
                col1, col2 = st.columns([5, 1])
                with col1:
                    st.markdown(f"**{c.titre}** · {c.date_debut[:10]} → {c.date_fin[:10]} "
                                f"· {len(c.champ_ids)} champ(s)")
                    if c.description:
                        st.caption(c.description)
                    # Lien direct (?campagne=...) : pour un flyer/QR code qui
                    # amène directement sur cette campagne, sans passer par
                    # "Par où commencer ?" — voir _campagne_depuis_url. Le
                    # code (lisible) fonctionne dès qu'il est défini ;
                    # l'uuid brut marche toujours, affiché en repli.
                    lien_campagne = f"{URL_BASE_APP}/entretien?campagne={c.code or c.id}"
                    st.caption(f"Lien direct : `{lien_campagne}`")
                with col2:
                    if st.button("Supprimer", key=f"del_campagne_{c.id}"):
                        admin_store.delete_campagne_prioritaire(c.id)
                        st.rerun()
                    st.download_button(
                        "Exporter les questions (PDF)", data=_export_campagne_pdf(c),
                        file_name=f"campagne_{c.id}.pdf", mime="application/pdf",
                        key=f"export_campagne_{c.id}",
                    )
                with st.expander(f"Voir les répondants — {c.titre}"):
                    _tableau_repondants_campagne(admin_store, c.champ_ids, campagne_id=c.id,
                                                 nom_fichier=f"repondants_{c.code or c.id}.xlsx")
                    _dossier_lieu_admin(admin_store, c)
                with st.expander(f"Accès partenaires — {c.titre}"):
                    _formulaire_acces_partenaires(admin_store, c)
                # Édition de la description seule (pas du reste de la
                # campagne : titre/champs/dates se corrigent en supprimant et
                # recréant) — affichée en amont du chat sur le hero d'un lien
                # direct, voir _hero_entree_directe, donc modifiable sans
                # repasser par la recréation complète de la campagne.
                with st.expander(f"Modifier description & message de clôture — {c.titre}"):
                    with st.form(f"modif_description_{c.id}"):
                        nouvelle_description = st.text_area(
                            "Description (affichée aux visiteurs arrivant par un lien direct)",
                            value=c.description or "", height=150,
                            help="Un retour à la ligne par idée/rubrique (ex. « Au programme : ... », "
                                 "« Pour qui : ... », « Calendrier : ... ») — chaque ligne s'affiche comme "
                                 "un paragraphe distinct dans l'encart, plutôt qu'un seul bloc de texte.",
                        )
                        nouveau_message_cloture = st.text_area(
                            "Message de clôture (affiché une fois, quand toutes les questions "
                            "prioritaires de la campagne ont été répondues)",
                            value=c.message_cloture or "", height=100,
                            help="Laisser vide pour le message générique par défaut.",
                        )
                        if st.form_submit_button("Enregistrer"):
                            c.description = nouvelle_description.strip() or None
                            c.message_cloture = nouveau_message_cloture.strip() or None
                            admin_store.save_campagne_prioritaire(c)
                            st.success("Mis à jour.")
                            st.rerun()
        else:
            st.caption("Aucune campagne prioritaire pour l'instant.")

        tous_les_champs = {f.id: f"{f.id} — {f.label}" for _, _, f in all_fields()}
        with st.form("nouvelle_campagne_form", clear_on_submit=True):
            titre = st.text_input("Titre de la campagne")
            code = st.text_input(
                "Code court pour le lien direct (optionnel)",
                help="Pour un flyer/QR code qui amène directement sur cette campagne "
                     "(?campagne=ce-code), sans repasser par « Par où commencer ? ». "
                     "Laissez vide pour un code dérivé automatiquement du titre.",
            )
            description = st.text_area(
                "Description (optionnel)",
                help="Un retour à la ligne par idée/rubrique (ex. « Au programme : ... », "
                     "« Pour qui : ... », « Calendrier : ... ») — chaque ligne s'affiche comme "
                     "un paragraphe distinct dans l'encart du lien direct, plutôt qu'un seul bloc de texte.",
            )
            champ_ids = st.multiselect("Champs du questionnaire existant", options=list(tous_les_champs.keys()),
                                        format_func=lambda cid: tous_les_champs[cid])
            questions_libres_brut = st.text_area(
                "Questions personnalisées (hors questionnaire, une par ligne)",
                help="Collées telles quelles, sans passer par le schéma — utile pour une question "
                     "ponctuelle propre à cette campagne. L'agent les posera comme les autres, et "
                     "la réponse sera capturée en note libre pour le lieu concerné.",
            )
            message_cloture = st.text_area(
                "Message de clôture (optionnel)",
                help="Affiché une seule fois par l'agent quand tous les champs de cette campagne sont "
                     "répondus — avant d'enchaîner normalement sur le reste de l'entretien. Laissez "
                     "vide pour un message générique.",
            )
            col1, col2 = st.columns(2)
            with col1:
                date_debut = st.date_input("Début")
            with col2:
                date_fin = st.date_input("Fin")
            if st.form_submit_button("Créer la campagne"):
                questions_libres = [f"libre::{q.strip()}" for q in questions_libres_brut.splitlines() if q.strip()]
                tous_champ_ids = champ_ids + questions_libres
                if not titre or not tous_champ_ids:
                    st.error("Titre et au moins un champ (du questionnaire ou personnalisé) sont requis.")
                else:
                    from src.db.store import CampagnePrioritaire
                    admin_store.save_campagne_prioritaire(CampagnePrioritaire(
                        titre=titre, description=description or None, champ_ids=tous_champ_ids,
                        date_debut=date_debut.isoformat(), date_fin=date_fin.isoformat(), cree_par=user_id,
                        message_cloture=message_cloture or None, code=_slug_campagne(code) or _slug_campagne(titre),
                    ))
                    st.success("Campagne créée.")
                    st.rerun()

    with st.expander("Données brutes : imports et saisies utilisateurs", expanded=False):
        st.caption(
            "Notes libres (imports CSV/CommunECter, anecdotes conversationnelles) et réponses "
            "structurées d'un lieu, éditables ou supprimables directement — modifiez une cellule "
            "puis « Enregistrer », ou supprimez une ligne via l'icône 🗑️ qui apparaît à sa gauche."
        )
        tous_les_lieux_admin = sorted(store.list_tiers_lieux(), key=lambda l: l.nom.lower())
        if not tous_les_lieux_admin:
            st.caption("Aucun lieu recensé pour l'instant.")
        else:
            lieu_choisi_nom = st.selectbox(
                "Lieu", options=[l.nom for l in tous_les_lieux_admin], key="admin_donnees_lieu",
            )
            lieu_admin = next(l for l in tous_les_lieux_admin if l.nom == lieu_choisi_nom)

            st.markdown("**Notes libres** *(imports CSV/CommunECter identifiés par leur source ; "
                        "sans source = capturé pendant l'entretien)*")
            notes = admin_store.get_free_text_notes(lieu_admin.id)
            if notes:
                df_notes = pd.DataFrame([
                    {"id": n["id"], "source": n.get("section_id") or "conversationnel", "texte": n["texte"]}
                    for n in notes
                ])
                edite_notes = st.data_editor(
                    df_notes, key=f"editor_notes_{lieu_admin.id}", use_container_width=True,
                    hide_index=True, num_rows="dynamic",
                    column_config={"id": None, "source": st.column_config.TextColumn(disabled=True)},
                )
                if st.button("Enregistrer les modifications", key=f"save_notes_{lieu_admin.id}"):
                    texte_avant = {n["id"]: n["texte"] for n in notes}
                    ids_apres = set(edite_notes["id"].dropna())
                    for note_id in set(texte_avant) - ids_apres:
                        admin_store.delete_free_text_note(note_id)
                    for _, row in edite_notes.iterrows():
                        if pd.notna(row["id"]) and row["texte"] != texte_avant.get(row["id"]):
                            admin_store.update_free_text_note(row["id"], row["texte"])
                    planifier_synthese_publique(lieu_admin.id, lieu_admin.nom)
                    st.success("Notes mises à jour.")
                    st.rerun()
            else:
                st.caption("Aucune note libre pour ce lieu.")

            st.markdown("**Réponses structurées** *(saisies via l'entretien)*")
            reponses_par_contrib = admin_store.get_all_answers_by_contributeur(lieu_admin.id)
            contribs_admin = {c.id: c for c in admin_store.list_contributeurs(lieu_admin.id)}
            lignes_reponses = []
            for contributeur_id, reponses in reponses_par_contrib.items():
                role = contribs_admin[contributeur_id].role if contributeur_id in contribs_admin else "?"
                for champ_id, valeur in reponses.items():
                    lignes_reponses.append({
                        "contributeur_id": contributeur_id, "champ_id": champ_id,
                        "rôle": ROLE_LABELS.get(role, role), "champ": field_label(champ_id),
                        "valeur": ", ".join(valeur) if isinstance(valeur, list) else str(valeur if valeur is not None else ""),
                    })
            if lignes_reponses:
                df_reponses_admin = pd.DataFrame(lignes_reponses)
                edite_reponses = st.data_editor(
                    df_reponses_admin, key=f"editor_reponses_{lieu_admin.id}", use_container_width=True,
                    hide_index=True, num_rows="dynamic",
                    column_config={
                        "contributeur_id": None, "champ_id": None,
                        "rôle": st.column_config.TextColumn(disabled=True),
                        "champ": st.column_config.TextColumn(disabled=True),
                    },
                )
                if st.button("Enregistrer les modifications", key=f"save_reponses_{lieu_admin.id}"):
                    avant = {(l["contributeur_id"], l["champ_id"]): l["valeur"] for l in lignes_reponses}
                    apres_cles = set(zip(edite_reponses["contributeur_id"], edite_reponses["champ_id"]))
                    for (cid, chid) in set(avant) - apres_cles:
                        admin_store.delete_answer(lieu_admin.id, cid, chid)
                    for _, row in edite_reponses.iterrows():
                        cle = (row["contributeur_id"], row["champ_id"])
                        if cle not in avant or row["valeur"] == avant[cle]:
                            continue
                        # Reconstruit le type d'origine (liste/bool/nombre) à partir
                        # de la valeur affichée en texte, pour ne pas corrompre les
                        # champs multi_choice/boolean/number en les réenregistrant
                        # comme de simples chaînes.
                        original = reponses_par_contrib[row["contributeur_id"]][row["champ_id"]]
                        if isinstance(original, list):
                            nouvelle_valeur = [v.strip() for v in row["valeur"].split(",") if v.strip()]
                        elif isinstance(original, bool):
                            nouvelle_valeur = row["valeur"].strip().lower() in ("true", "vrai", "oui", "1")
                        elif isinstance(original, (int, float)):
                            try:
                                nouvelle_valeur = float(row["valeur"]) if "." in row["valeur"] else int(row["valeur"])
                            except ValueError:
                                nouvelle_valeur = row["valeur"]
                        else:
                            nouvelle_valeur = row["valeur"]
                        admin_store.save_answer(lieu_admin.id, row["contributeur_id"], row["champ_id"], nouvelle_valeur)
                    planifier_synthese_publique(lieu_admin.id, lieu_admin.nom)
                    st.success("Réponses mises à jour.")
                    st.rerun()
            else:
                st.caption("Aucune réponse structurée pour ce lieu.")

    with st.expander("Synthèses des lieux (enrichissement IA)", expanded=False):
        st.caption(
            "Régénère le résumé, les enjeux, besoins, mots-clés et catégories de chaque lieu à partir "
            "de ses réponses actuelles. Seuls les lieux dont les réponses ont changé depuis le dernier "
            "enrichissement sont retraités (comparaison par empreinte des réponses, faite pour tous les "
            "lieux d'un coup avant de commencer). Si la page s'interrompt en cours de route, relancer "
            "reprend là où elle s'était arrêtée : les lieux déjà refaits sont à jour et ne sont plus comptés."
        )
        force_tous = st.checkbox(
            "Retraiter aussi les lieux déjà à jour (force)", value=False,
            help="Utile après une modification du prompt d'enrichissement lui-même, pas pour un usage courant.",
        )
        if st.button("Régénérer les synthèses"):
            from src.agent.enrichissement import enrich_lieu
            # Module neuf (et pas une méthode de Store) : voir son en-tête.
            from src.agent.enrichissement_lot import lieux_a_enrichir

            # Tri groupé d'abord (~15 s pour ~4000 lieux) : vérifier les lieux
            # un par un prenait plus de 20 min, et toute relance de la page
            # (clic, connexion coupée) repartait du premier lieu.
            with st.spinner("Recherche des lieux à régénérer…"):
                tous_les_lieux = admin_store.list_tiers_lieux()
                lieux_admin = lieux_a_enrichir(admin_store, tous_les_lieux, force=force_tous)
            st.caption(f"{len(lieux_admin)} lieu(x) à régénérer sur {len(tous_les_lieux)}.")
            progress = st.progress(0.0)
            statut = st.empty()
            enrichis, inchanges, erreurs = 0, 0, []
            for i, lieu in enumerate(lieux_admin):
                statut.caption(f"{lieu.nom}...")
                try:
                    _, updated = enrich_lieu(admin_store, lieu.id, force=force_tous, nom_lieu=lieu.nom)
                    if updated:
                        enrichis += 1
                    else:
                        inchanges += 1
                except Exception as exc:
                    erreurs.append(f"{lieu.nom} : {exc}")
                progress.progress((i + 1) / len(lieux_admin))
            statut.empty()
            progress.empty()
            message = (f"{enrichis} lieu(x) régénéré(s) sur {len(tous_les_lieux)}, "
                       f"{len(tous_les_lieux) - enrichis - len(erreurs)} déjà à jour.")
            if erreurs:
                st.warning(message + f" {len(erreurs)} erreur(s) :\n" + "\n".join(erreurs))
            else:
                st.success(message)

    with st.expander("Recherche web : sites des lieux", expanded=False):
        st.caption(
            "Scanne la page d'accueil du site externe de chaque lieu (déjà connu via l'import "
            "CommunECter pour la plupart) pour en extraire ce que le questionnaire ne couvre pas "
            "encore — capturé en note libre, exploité au prochain « Régénérer les synthèses » "
            "ci-dessus. Un site indisponible ou sans contenu utile n'interrompt jamais le scan des "
            "autres lieux. Toujours manuel : contrairement aux réponses déjà en base, un site web "
            "réel est imprévisible (lent, mal formé, hors ligne) et mérite d'être supervisé."
        )
        if st.button("Scanner les sites des lieux référencés"):
            from src.agent.web_crawl import extraire_et_enregistrer
            from src.db.supabase_store import SupabaseStore

            if isinstance(admin_store, SupabaseStore):
                from src.db.migrate_sqlite_to_supabase import get_or_create_service_user
                owner_user_id = get_or_create_service_user(admin_store.client, "web-crawl-lieux")
            else:
                owner_user_id = "web-crawl-lieux"

            a_scanner = []
            for lieu in admin_store.list_tiers_lieux():
                derive = admin_store.get_lieu_derive(lieu.id)
                if derive and derive.lien_externe:
                    a_scanner.append((lieu, derive.lien_externe))

            if not a_scanner:
                st.caption("Aucun lieu n'a de site externe renseigné pour l'instant.")
            else:
                progress = st.progress(0.0)
                statut = st.empty()
                enregistres, rien_dutile, erreurs = 0, 0, []
                for i, (lieu, url) in enumerate(a_scanner):
                    statut.caption(f"{lieu.nom} ({url})...")
                    contributeur = admin_store.get_or_create_contributeur(owner_user_id, lieu.id, Role.AUTRE.value)
                    resultat = extraire_et_enregistrer(admin_store, lieu.id, contributeur.id, lieu.nom, url)
                    if resultat == "enregistre":
                        enregistres += 1
                    elif resultat == "rien_d_utile":
                        rien_dutile += 1
                    else:
                        erreurs.append(f"{lieu.nom} : {resultat}")
                    progress.progress((i + 1) / len(a_scanner))
                statut.empty()
                progress.empty()
                message = f"{enregistres} lieu(x) avec du contenu extrait, {rien_dutile} sans contenu utile."
                if erreurs:
                    st.warning(message + f" {len(erreurs)} erreur(s) :\n" + "\n".join(erreurs))
                else:
                    st.success(message)

    with st.expander("Base de connaissances générale (pas rattachée à un lieu)", expanded=False):
        st.caption(
            "Verse directement dans l'index vectoriel de la Bibliothèque (cherchable tout de "
            "suite, sans passer par un lieu ni un enrichissement) — même mécanisme que le "
            "bouton « 🧠 Nourrir l'intelligence » de la Bibliothèque."
        )
        from src.agent.web_crawl import ARTICLES_TROIS_TIERS_IDS, dernier_ajout_connaissance

        st.markdown("**Base de connaissances Trois-Tiers**")
        st.caption(
            f"Scanne les {len(ARTICLES_TROIS_TIERS_IDS)} articles publics connus de "
            "troistiers.space/knowledge — liste figée au moment où elle a été relevée, pas de "
            "découverte automatique des nouveaux articles pour l'instant."
        )
        dernier_scan = dernier_ajout_connaissance("connaissance_trois_tiers")
        st.caption(f"🕓 Dernier scan : {dernier_scan[:16].replace('T', ' ')}" if dernier_scan
                   else "🕓 Jamais scanné sur cette base.")
        if st.button("Scanner la base de connaissances Trois-Tiers"):
            from src.agent.web_crawl import crawler_trois_tiers

            progress = st.progress(0.0)
            statut = st.empty()

            def _maj_progress(i, total, url):
                statut.caption(f"{url}...")
                progress.progress(i / total)

            resultats = crawler_trois_tiers(admin_store, callback=_maj_progress)
            statut.empty()
            progress.empty()
            message = (f"{resultats['ajoutes']} article(s) ajouté(s) à la base de connaissances, "
                       f"{resultats['rien_d_utile']} sans contenu utile.")
            if resultats["erreurs"]:
                st.warning(message + f" {len(resultats['erreurs'])} erreur(s) :\n" + "\n".join(resultats["erreurs"]))
            else:
                st.success(message)

        st.divider()
        st.markdown("**Ajouter une connaissance depuis un lien**")
        st.caption(
            "Pour une recherche ponctuelle sur un sujet, ou un document long (rapport, guide) : "
            "trouvez la page ou le document vous-même (Google, un Google Docs partagé, un site "
            "spécialisé...) et collez son lien ici. Découpé en plusieurs passages plutôt que réduit "
            "à un seul résumé — un rapport détaillant plusieurs cas garde le détail de chacun, "
            "cherchable individuellement, au lieu d'être noyé dans une synthèse globale."
        )
        url_connaissance = st.text_input("URL à analyser", key="admin_connaissance_url")
        if st.button("Analyser et ajouter") and url_connaissance.strip():
            from src.agent.web_crawl import ajouter_connaissance_longue, fetch_page_text_complet

            url_connaissance = url_connaissance.strip()
            try:
                with st.spinner("Récupération du document..."):
                    texte_complet = fetch_page_text_complet(url_connaissance)
            except Exception as exc:
                st.error(f"Impossible de récupérer ce document : {exc}")
                texte_complet = None
            if texte_complet:
                with st.spinner("Découpage et ajout à la base de connaissances..."):
                    resultat = ajouter_connaissance_longue(
                        admin_store, texte_complet, f"une recherche ponctuelle ({url_connaissance})",
                    )
                if resultat.get("erreur"):
                    st.error(resultat["erreur"])
                elif resultat.get("chunks"):
                    st.success(f"Ajouté à la base de connaissances : {resultat['chunks']} passage(s).")
                    st.session_state["admin_extraction_source"] = {
                        "texte": texte_complet, "label": f"une recherche ponctuelle ({url_connaissance})",
                    }
                else:
                    st.info("Aucun contenu exploitable trouvé sur ce lien.")

        st.divider()
        st.markdown("**Ajouter une connaissance depuis un fichier**")
        st.caption(
            "Pour un document dont vous n'avez pas de lien direct (reçu par email, scanné, pas "
            "encore publié en ligne) : déposez-le ici. Même traitement que par lien — découpé en "
            "plusieurs passages, pas réduit à un seul résumé."
        )
        fichier_connaissance = st.file_uploader(
            "Document à analyser", type=["txt", "docx", "pdf"], key="admin_connaissance_fichier",
        )
        if fichier_connaissance is not None and st.button("Analyser et ajouter le fichier"):
            from src.agent.web_crawl import ajouter_connaissance_longue, extraire_texte_fichier

            try:
                with st.spinner("Lecture du document..."):
                    texte_complet = extraire_texte_fichier(fichier_connaissance)
            except Exception as exc:
                st.error(f"Impossible de lire ce fichier : {exc}")
                texte_complet = None
            if texte_complet and texte_complet.strip():
                with st.spinner("Découpage et ajout à la base de connaissances..."):
                    resultat = ajouter_connaissance_longue(
                        admin_store, texte_complet, f"un document déposé ({fichier_connaissance.name})",
                    )
                if resultat.get("erreur"):
                    st.error(resultat["erreur"])
                elif resultat.get("chunks"):
                    st.success(f"Ajouté à la base de connaissances : {resultat['chunks']} passage(s).")
                    st.session_state["admin_extraction_source"] = {
                        "texte": texte_complet, "label": f"un document déposé ({fichier_connaissance.name})",
                    }
                else:
                    st.info("Aucun contenu exploitable trouvé dans ce fichier.")
            elif texte_complet is not None:
                # Même cas que dans l'entretien (voir _transmettre_source_entretien) : un PDF
                # scanné sans couche de texte n'échoue pas, mais n'extrait rien — sans ce
                # message, le clic ne produirait aucun retour visible.
                st.info("Aucun texte exploitable trouvé dans ce fichier (PDF scanné sans couche de texte ?).")

        source_extraction = st.session_state.get("admin_extraction_source")
        if source_extraction:
            st.divider()
            st.caption(f"Dernier document ajouté : {source_extraction['label']}")
            if st.button("🔎 Repérer des lieux candidats dans ce document"):
                from src.agent.extraction_lieux import extraire_candidats

                with st.spinner("Analyse du document à la recherche de lieux nommés..."):
                    resultat_extraction = extraire_candidats(
                        admin_store, source_extraction["texte"], source_extraction["label"])
                if resultat_extraction.get("erreur"):
                    st.error(resultat_extraction["erreur"])
                else:
                    st.success(_message_resultat_extraction(resultat_extraction) + " — à valider ci-dessous.")
                    st.session_state.pop("admin_extraction_source", None)

        st.divider()
        st.markdown("**Relancer sur un document déjà ajouté**")
        from src.agent.extraction_lieux import lister_documents_ingeres, recomposer_texte_document

        documents_ingeres = lister_documents_ingeres()
        if not documents_ingeres:
            st.caption("Aucun document (lien ou fichier) ajouté pour l'instant.")
        else:
            options_documents = {
                f"{d['source_label']} — {d['n_passages']} passage(s)"
                + (f", ajouté le {d['date_ajout'][:10]}" if d["date_ajout"] else ""): d["source_label"]
                for d in documents_ingeres
            }
            choix_document = st.selectbox(
                "Document déjà indexé", list(options_documents),
                help="Reconstitue le document depuis ses passages déjà indexés — pas besoin de re-uploader.",
            )
            if st.button("🔎 Repérer des lieux candidats dans ce document", key="extraction_document_existant"):
                from src.agent.extraction_lieux import extraire_candidats

                source_label_choisie = options_documents[choix_document]
                with st.spinner("Reconstitution du document et analyse..."):
                    texte_reconstitue = recomposer_texte_document(source_label_choisie)
                    resultat_extraction = extraire_candidats(admin_store, texte_reconstitue, source_label_choisie)
                if resultat_extraction.get("erreur"):
                    st.error(resultat_extraction["erreur"])
                else:
                    st.success(_message_resultat_extraction(resultat_extraction) + " — à valider ci-dessous.")

    candidats_lieux_en_attente = admin_store.list_candidats_lieux(statut="propose")
    titre_candidats = "Lieux candidats extraits des connaissances"
    if candidats_lieux_en_attente:
        titre_candidats += f" ({len(candidats_lieux_en_attente)} à valider)"
    with st.expander(titre_candidats, expanded=bool(candidats_lieux_en_attente)):
        st.caption(
            "Lieux nommés repérés par l'IA dans un document ajouté à la base de connaissances "
            "(bouton « Repérer des lieux candidats » ci-dessus). Rien n'est écrit sans validation : "
            "pour un nom inconnu du recensement, Accepter crée le lieu (synthèse minimale tirée du "
            "document, PAS publié au Portfolio) ; pour un lieu déjà recensé, Accepter ajoute une simple "
            "note citant le document, sans jamais toucher aux données existantes de ce lieu. Rejeter "
            "écarte le candidat définitivement, dans les deux cas."
        )
        if not candidats_lieux_en_attente:
            st.caption("Aucun candidat en attente de validation.")
        else:
            from src.agent.extraction_lieux import (compiler_info_lieu_existant, creer_lieu_depuis_candidat,
                                                    rejeter_candidat, suggerer_lieu_proche)

            ACTION_IGNORER = "— Ignorer —"
            ACTION_CREER = "✅ Accepter (nouveau lieu)"
            ACTION_MAJ = "🔗 Mettre à jour (lieu existant)"
            ACTION_REJETER = "❌ Rejeter"
            SANS_CIBLE = "—"

            st.caption(
                "Pour chaque candidat, choisissez une action, puis « Appliquer » une seule fois — plus "
                "rapide que traiter chaque candidat un par un quand il y en a beaucoup. Accepter crée un "
                "nouveau lieu (synthèse minimale tirée du document, PAS publié au Portfolio). Mettre à jour "
                "ajoute une simple note au lieu choisi dans « Lieu existant », sans jamais toucher à ses "
                "données. Par défaut, un candidat déjà rapproché d'un lieu par l'IA est préréglé sur Mettre "
                "à jour, vers ce lieu ; vous pouvez changer le lieu cible, ou choisir Accepter à la place."
            )
            noms_lieux = sorted(l.nom for l in store.list_tiers_lieux())
            lieux_pour_suggestion = store.list_tiers_lieux()  # une seule lecture pour toute la liste
            lignes_candidats = []
            for candidat in candidats_lieux_en_attente:
                lieu_deja_recense = bool(candidat.tiers_lieu_id)
                if lieu_deja_recense:
                    cible = next((l.nom for l in lieux_pour_suggestion if l.id == candidat.tiers_lieu_id), None)
                    action_defaut = ACTION_MAJ
                else:
                    lieu_proche = suggerer_lieu_proche(candidat.nom, lieux_pour_suggestion)
                    cible = lieu_proche.nom if lieu_proche else None
                    action_defaut = ACTION_IGNORER
                localisation = ", ".join(x for x in (candidat.commune, candidat.pays) if x)
                description = candidat.description + (f" « {candidat.citation} »" if candidat.citation else "")
                lignes_candidats.append({
                    "id": candidat.id, "Action": action_defaut, "Nom": candidat.nom,
                    "Ressemblance détectée": cible or "", "Lieu existant": cible or SANS_CIBLE,
                    "Localisation": localisation, "Description": description, "Source": candidat.source_label,
                })

            with st.form("form_candidats_lieux"):
                edite_candidats = st.data_editor(
                    pd.DataFrame(lignes_candidats), key="editor_candidats_lieux", use_container_width=True,
                    hide_index=True,
                    disabled=["Nom", "Ressemblance détectée", "Localisation", "Description", "Source"],
                    column_config={
                        "id": None,
                        "Action": st.column_config.SelectboxColumn(
                            options=[ACTION_IGNORER, ACTION_CREER, ACTION_MAJ, ACTION_REJETER], required=True),
                        "Lieu existant": st.column_config.SelectboxColumn(options=[SANS_CIBLE] + noms_lieux,
                                                                          required=True),
                        "Ressemblance détectée": st.column_config.TextColumn(
                            help="Lieu déjà recensé que l'IA (ou une simple ressemblance de noms) rapproche "
                                 "de ce candidat — vide si aucun."),
                        "Description": st.column_config.TextColumn(width="large"),
                    },
                )
                soumis = st.form_submit_button("Appliquer")

            if soumis:
                candidats_par_id = {c.id: c for c in candidats_lieux_en_attente}
                crees, notees, rejetes, orphelins, sans_cible = 0, 0, 0, 0, 0
                for _, ligne in edite_candidats.iterrows():
                    action = ligne["Action"]
                    if action == ACTION_IGNORER:
                        continue
                    candidat = candidats_par_id[ligne["id"]]
                    if action == ACTION_REJETER:
                        rejeter_candidat(admin_store, candidat.id, user_id)
                        rejetes += 1
                    elif action == ACTION_CREER:
                        creer_lieu_depuis_candidat(admin_store, candidat, user_id)
                        crees += 1
                    elif action == ACTION_MAJ:
                        nom_cible = ligne["Lieu existant"]
                        if nom_cible == SANS_CIBLE:
                            sans_cible += 1
                            continue
                        lieu_cible = next((l for l in lieux_pour_suggestion if l.nom == nom_cible), None)
                        lieu = compiler_info_lieu_existant(admin_store, candidat, user_id,
                                                           tiers_lieu_id=lieu_cible.id if lieu_cible else None)
                        if lieu is None:
                            orphelins += 1
                        else:
                            notees += 1
                message = []
                if crees:
                    message.append(f"{crees} lieu(x) créé(s)")
                if notees:
                    message.append(f"{notees} note(s) ajoutée(s)")
                if rejetes:
                    message.append(f"{rejetes} candidat(s) rejeté(s)")
                if sans_cible:
                    message.append(f"{sans_cible} ignoré(s) (« Mettre à jour » sans lieu choisi)")
                if orphelins:
                    message.append(f"{orphelins} candidat(s) laissé(s) de côté (lieu supprimé depuis)")
                st.success(", ".join(message) if message else "Aucune action choisie.")
                st.rerun()

    with st.expander("Complétion des lieux (profondeur du questionnaire)", expanded=False):
        st.caption(
            "Pour chaque lieu, part des questions actuellement actives (tous rôles confondus, "
            "compte tenu du pays et des branches déjà révélées par les réponses) qui ont une "
            "réponse — mesure la profondeur du recensement, pas seulement le minimum obligatoire. "
            "Triés du plus complété au moins complété. La colonne Campagnes ne liste que les "
            "campagnes auxquelles le lieu a effectivement répondu, pas toutes les campagnes."
        )
        tous_les_lieux_completion = sorted(store.list_tiers_lieux(), key=lambda l: l.nom.lower())
        if not tous_les_lieux_completion:
            st.caption("Aucun lieu recensé pour l'instant.")
        else:
            toutes_campagnes = store.list_campagnes_prioritaires()
            # Groupé (un aller-retour, pas un par lieu) — avec ~4000 lieux,
            # un store.get_answers(lieu.id) par lieu dans la boucle (vécu)
            # déclenchait ~4000 requêtes individuelles et bloquait la page
            # admin entière. Même fusion que get_answers (toutes les réponses
            # non bloquées d'un lieu, tous contributeurs confondus) à partir
            # de get_all_answers_by_contributeur_batch, déjà groupé ailleurs.
            reponses_par_lieu_brut = store.get_all_answers_by_contributeur_batch(
                [l.id for l in tous_les_lieux_completion])
            lignes_completion = []
            for lieu in tous_les_lieux_completion:
                answers = {}
                for reponses_contributeur in reponses_par_lieu_brut.get(lieu.id, {}).values():
                    answers.update(reponses_contributeur)
                country_code = country_code_for(answers.get("pays") or lieu.pays)
                stats = completion_stats(answers, None, country_code)
                badges_campagnes = []
                for campagne in toutes_campagnes:
                    stats_campagne = campagne_completion_stats(answers, campagne.champ_ids)
                    if stats_campagne and stats_campagne["repondus"] > 0:
                        badges_campagnes.append(
                            f"{campagne.titre} : {stats_campagne['repondus']}/{stats_campagne['total']} "
                            f"({stats_campagne['pourcentage']}%)"
                        )
                lignes_completion.append({
                    "Lieu": lieu.nom, "Complétion": stats["pourcentage"],
                    "Questions répondues": f"{stats['repondus']}/{stats['total']}",
                    "Campagnes": "; ".join(badges_campagnes) if badges_campagnes else "—",
                })
            st.dataframe(
                pd.DataFrame(lignes_completion).sort_values("Complétion", ascending=False),
                use_container_width=True, hide_index=True,
                column_config={"Complétion": st.column_config.ProgressColumn(
                    "Complétion", min_value=0, max_value=100, format="%d%%",
                )},
            )

    with st.expander("Schéma de l'entretien (lecture seule)", expanded=False):
        for module in QUESTIONNAIRE + MODULES_CAMPAGNES:
            statut = ("· hors entretien, campagnes uniquement" if module in MODULES_CAMPAGNES
                      else "· optionnel" if module.optional else "· obligatoire")
            st.markdown(f"#### {module.title} {statut}")
            for section in module.sections:
                cond = _condition_text(section.condition)
                titre_section = f"{section.title}" + (f" — actif si {cond}" if cond else "")
                with st.expander(titre_section):
                    for f in section.fields:
                        roles = ", ".join(r.value for r in f.roles) if f.roles else "tous rôles"
                        fcond = _condition_text(f.condition)
                        ligne = f"`{f.id}` — {f.label} ({f.type.value}, {roles}"
                        ligne += ", requis)" if f.required else ")"
                        if fcond:
                            ligne += f" — actif si {fcond}"
                        st.markdown(ligne)


def _sauvegarder_conversation_bibliotheque(store, user_id: str) -> None:
    """Auto-save après chaque échange — jamais bloquant : une conversation
    non sauvegardée (table absente avant migration_003, erreur réseau...)
    ne doit jamais interrompre la Bibliothèque elle-même, seul l'historique
    en pâtit."""
    from src.db.store import ConversationBibliotheque

    historique = st.session_state.get("rag_history", [])
    if not historique:
        return
    premiere_question = next((texte for role, texte in historique if role == "user"), "Conversation")
    titre = (premiere_question[:60] + "…") if len(premiere_question) > 60 else premiere_question
    try:
        conv_id = store.save_conversation_bibliotheque(ConversationBibliotheque(
            id=st.session_state.get("rag_conversation_id", ""),
            user_id=user_id, titre=titre,
            messages=[{"role": role, "content": texte} for role, texte in historique],
        ))
        st.session_state["rag_conversation_id"] = conv_id
    except Exception:
        pass


def _ouvrir_conversation_bibliotheque(store, conversation_id: str) -> None:
    conv = store.get_conversation_bibliotheque(conversation_id)
    if conv is None:
        return
    st.session_state["rag_history"] = [(m["role"], m["content"]) for m in conv.messages]
    st.session_state["rag_conversation_id"] = conv.id
    # Même précaution que "Nouvelle conversation" : une question encore en
    # file au moment du clic ne doit pas finir répondue dans CETTE conversation
    # rouverte, sans rapport avec elle.
    st.session_state.pop("rag_file_attente_questions", None)
    # Reconstruit un contexte simplifié (texte seul, sans les blocs tool_use/
    # tool_result des échanges passés) plutôt que l'état exact de l'API — un
    # nouvel appel de tool se refait naturellement si besoin pour la
    # question suivante ; largement suffisant pour que l'agent continue la
    # conversation de façon cohérente.
    if "rag_agent" in st.session_state:
        st.session_state["rag_agent"].messages = [
            {"role": m["role"], "content": m["content"]} for m in conv.messages
        ]


QUESTIONS_FREQUENTES_BIBLIOTHEQUE = [
    "bibliotheque.question_frequente_1",
    "bibliotheque.question_frequente_2",
    "bibliotheque.question_frequente_3",
    "bibliotheque.question_frequente_4",
]


def rag_tab(store, user_id: str):
    st.title(t("bibliotheque.title"))
    st.caption(t("bibliotheque.caption"))
    if not RAG_DISPONIBLE:
        st.info(
            "VOYAGE_API_KEY n'est pas configuré (voir .env.example) : l'assistant "
            "RAG a besoin des embeddings Voyage AI pour rechercher dans le corpus "
            "documentaire. Configurez la clé, déposez des fichiers dans data/raw/, "
            "lancez `python -m src.ingest.build_index`, puis revenez ici."
        )
        return
    if not os.environ.get("ANTHROPIC_API_KEY"):
        st.error("ANTHROPIC_API_KEY n'est pas configuré (voir .env.example).")
        return

    if "rag_agent" not in st.session_state:
        from src.agent.rag_agent import RagAgent
        from src.agent.rag_tools import RagToolHandler

        try:
            with st.spinner("Chargement de la bibliothèque..."):
                st.session_state["rag_agent"] = RagAgent(RagToolHandler(store), user_id=user_id)
            st.session_state["rag_history"] = []
        except Exception as exc:
            # L'initialisation de ChromaDB (index vectoriel local) peut échouer
            # sur certains environnements (ex. état du disque après un reboot) —
            # ne doit jamais faire planter tout le script (et donc les autres
            # onglets, qui s'exécutent dans le même passage) pour un onglet
            # secondaire.
            st.error(f"Bibliothèque temporairement indisponible : {exc}")
            return

    with st.expander(t("bibliotheque.conversations_titre"), expanded=False):
        if st.button(t("bibliotheque.nouvelle_conversation")):
            st.session_state["rag_history"] = []
            st.session_state["rag_agent"].messages = []
            st.session_state.pop("rag_conversation_id", None)
            # Sans ça, une question encore en file au moment du clic aurait
            # fini par obtenir sa réponse dans la conversation VIERGE qui
            # vient de démarrer, plutôt que d'être simplement abandonnée.
            st.session_state.pop("rag_file_attente_questions", None)
            st.rerun()
        conversations = store.list_conversations_bibliotheque(user_id)
        if not conversations:
            st.caption(t("bibliotheque.aucune_conversation"))
        for conv in conversations:
            col_titre, col_ouvrir, col_suppr = st.columns([6, 2, 1])
            with col_titre:
                st.caption(f"{conv.titre or 'Conversation'} · {(conv.maj_le or '')[:16]}")
            with col_ouvrir:
                if st.button("Ouvrir", key=f"ouvrir_conv_{conv.id}", use_container_width=True):
                    _ouvrir_conversation_bibliotheque(store, conv.id)
                    st.rerun()
            with col_suppr:
                if st.button("🗑️", key=f"suppr_conv_{conv.id}"):
                    store.delete_conversation_bibliotheque(conv.id)
                    st.rerun()

    modele_rag = st.radio(
        "Vitesse ou profondeur",
        options=list(MODELES_CHAT),
        format_func=lambda cle: MODELES_CHAT[cle][0],
        horizontal=True,
        key="modele_rag",
        help="Rapide : réponses plus vite. Approfondi : réponses plus fouillées, plus lent.",
    )
    st.session_state["rag_agent"].model = MODELES_CHAT[modele_rag][1]

    question_suggeree = None
    if not st.session_state["rag_history"]:
        # Questions fréquentes en chips, seulement avant le premier message —
        # une fois la conversation lancée elles n'ont plus lieu d'être et
        # laissent la place à l'historique, comme un point de départ plutôt
        # qu'une barre d'outils permanente.
        st.caption(t("bibliotheque.questions_frequentes"))
        cols_suggestions = st.columns(4)
        for col, cle in zip(cols_suggestions, QUESTIONS_FREQUENTES_BIBLIOTHEQUE):
            with col:
                if st.button(t(cle), key=f"suggestion_{cle}", use_container_width=True):
                    question_suggeree = t(cle)

    # Conteneur nommé (CSS .st-key-bibliotheque_messages, voir theme.py) :
    # ancre les messages en bas de l'espace disponible plutôt qu'en haut de la
    # page pour une conversation courte, comme entretien_tab.
    with st.container(key="bibliotheque_messages"):
        for i, (speaker, text) in enumerate(st.session_state["rag_history"]):
            with st.chat_message(speaker):
                st.write(text)
                if speaker != "assistant":
                    continue
                # Une info utile peut émerger d'une discussion (recherche web
                # ponctuelle par l'agent, recoupement entre lieux...) sans jamais
                # avoir été écrite nulle part. Icône discrète (visible au survol
                # du message, via la règle CSS ciblant stChatMessage dans
                # theme.py) plutôt qu'un bouton pleine largeur toujours affiché :
                # une action secondaire, pas une action principale du chat.
                if st.button("🧠", key=f"capture_savoir_btn_{i}",
                             help="Nourrir l'intelligence : verse ce texte dans la base de connaissances "
                                  "générale de la Bibliothèque, cherchable tout de suite."):
                    from src.agent.embeddings import VoyageEmbedder
                    from src.agent.vectorstore import get_vectorstore
                    import uuid

                    with st.spinner("Ajout à la base de connaissances..."):
                        embedder = VoyageEmbedder()
                        embedding = embedder.embed_documents([text])[0]
                        get_vectorstore().upsert(
                            ids=[f"bibliotheque_{uuid.uuid4()}"],
                            embeddings=[embedding],
                            documents=[text],
                            metadatas=[{"doc_type": "connaissance_bibliotheque", "source_file": "Bibliothèque"}],
                        )
                    st.toast("Ajouté à la base de connaissances.", icon="🧠")

        # Rendu ici (même conteneur que l'historique, juste après) plutôt
        # qu'après un st.rerun() séparé — voir la même note dans
        # entretien_tab : le streaming donne un premier retour en quelques
        # instants, plus besoin d'attendre la réponse complète.
        if st.session_state.get("rag_file_attente_questions"):
            prochaine_question = st.session_state["rag_file_attente_questions"][0]
            with st.chat_message("assistant"):
                echec = {}
                with st.spinner("L'agent réfléchit…"):
                    reply = st.write_stream(
                        _agent_stream_surveille(st.session_state["rag_agent"], prochaine_question, echec)
                    )
            if echec.get("echec"):
                st.error(_MESSAGE_ERREUR_AGENT)
                # Reste en tête de file : voir la même note dans entretien_tab.
                return
            st.session_state["rag_history"].append(("assistant", reply))
            _notifier_reponse_prete()
            st.session_state["rag_file_attente_questions"].pop(0)
            _sauvegarder_conversation_bibliotheque(store, user_id)
            st.rerun()

    lang_code = "fr-FR" if st.session_state.get("ui_lang", "fr") == "fr" else "en-US"
    voice_question = consume_voice_transcript()
    bouton_dictee(lang_code, label=t("voice.dicter_question"))
    question = st.chat_input(t("chat.bibliotheque_placeholder")) or voice_question or question_suggeree
    if question:
        # File d'attente (liste), même principe que entretien_tab : le champ
        # reste actif pendant une recherche en cours, plusieurs questions
        # posées à la suite s'accumulent ici plutôt que de s'écraser.
        st.session_state["rag_history"].append(("user", question))
        st.session_state.setdefault("rag_file_attente_questions", []).append(question)
        st.rerun()


_session_refresh_faite = False  # module-level : remis à False à chaque script run (Streamlit ré-exécute
                                  # tout le module à chaque rerun), pas à chaque appel de _resolve_store


def _garder_session_supabase_active(client) -> None:
    """Le jeton d'accès Supabase (JWT) expire par défaut après ~1h. La
    librairie rafraîchit automatiquement la session dans get_session() si
    elle est expirée ou proche de l'être (via le refresh_token déjà posé en
    cookie à la connexion) — mais seulement si get_session() est appelée.
    Rien dans l'app ne l'appelait après la connexion initiale, donc un
    onglet resté ouvert plus d'une heure voyait toute requête Supabase
    suivante échouer avec "JWT expired" (PGRST303), constaté en production
    sur la Bibliothèque. Appelé ici, à chaque résolution de store (donc à
    chaque rendu de page), pour que ça n'arrive plus.

    Le garde-fou module-level est indispensable : _resolve_store() est
    appelée PLUSIEURS FOIS dans un même passage de script (une fois dans
    main() pour sonder si la section admin doit apparaître, une fois de
    plus dans la fonction de la page sélectionnée) — sans lui, save_cookie()
    (donc le composant cookie) était invoqué deux fois avec la même clé fixe
    dans le même run, ce que Streamlit interdit (StreamlitDuplicateElementKey,
    constaté en production sur la Bibliothèque)."""
    global _session_refresh_faite
    if _session_refresh_faite:
        return
    _session_refresh_faite = True
    try:
        session = client.auth.get_session()
    except Exception:
        return
    if session and session.refresh_token:
        save_session_cookie(session.refresh_token)


def _resolve_store(user_id: str):
    if st.session_state.get("use_admin_store"):
        return get_admin_store()
    supabase_client = st.session_state.get("supabase_client") if SUPABASE_CONFIGURED else None
    if supabase_client is not None:
        _garder_session_supabase_active(supabase_client)
    return get_store(client=supabase_client)


def _est_admin(store, user_id: str) -> bool:
    # En LOCAL_DEV_AUTOLOGIN, le store est déjà admin (service_role) : pas de
    # table `admins` à consulter, l'accès complet est déjà acquis par construction.
    return bool(st.session_state.get("use_admin_store")) or store.is_admin(user_id)


def _rendre_isole(nom_page: str, fonction, *args) -> None:
    # Chaque page est rendue défensivement : une erreur y reste locale,
    # affichée sur place, sans jamais empêcher les autres pages de
    # fonctionner normalement (héritage de l'ancien découpage en onglets,
    # où st.tabs() exécutait tout dans le même passage de script — avec
    # st.navigation(), chaque page a déjà son propre passage isolé, mais on
    # garde ce filet dans le doute plutôt que de laisser une trace brute).
    try:
        fonction(*args)
    except Exception as exc:
        st.error(f"« {nom_page} » a rencontré une erreur : {exc}")


# --- Pages nécessitant une connexion : chacune vérifie l'authentification
# elle-même (auth_screen() est idempotent — renvoie immédiatement l'id déjà
# en session_state si une page précédente s'est déjà authentifiée) plutôt que
# de la gater au niveau de st.navigation(), pour qu'Observatoire et Portfolio
# restent accessibles sans connexion dans le même menu de navigation.

def page_entretien() -> None:
    # Colonne de gauche masquée dès CET écran (pas seulement une fois connecté
    # dans entretien_tab) : un lien direct (?campagne=... ou ?entretien=
    # general) amène d'abord sur l'écran de connexion (auth_screen, partagé
    # avec les autres pages) — sans ce masquage ici, le menu restait visible
    # le temps de taper l'email/le code, contredisant "sans colonne de
    # gauche" pour toute la session. Signalé concrètement : le lien de
    # campagne affichait encore le menu.
    if _mode_entree_directe_actif():
        st.markdown(_CSS_ENTREE_DIRECTE, unsafe_allow_html=True)
    user_id = auth_screen()
    if not user_id:
        return
    store = _resolve_store(user_id)
    _rendre_isole("Compléter l'histoire", entretien_tab, store, user_id)


def page_bibliotheque() -> None:
    user_id = auth_screen()
    if not user_id:
        return
    if st.session_state.get("_page_vient_de_changer"):
        # Revenir sur cet onglet depuis un autre repart d'une conversation
        # vierge — la conversation précédente n'est pas perdue (déjà
        # sauvegardée à chaque tour, voir _sauvegarder_conversation_
        # bibliotheque), juste plus affichée par défaut ; réouvrable via
        # "Vos conversations". Ne s'applique qu'au changement d'onglet, pas
        # à un rerun normal causé par un widget à l'intérieur de la page
        # elle-même (question posée, bouton cliqué...).
        st.session_state.pop("rag_agent", None)
        st.session_state.pop("rag_history", None)
        st.session_state.pop("rag_conversation_id", None)
        st.session_state.pop("rag_file_attente_questions", None)
    store = _resolve_store(user_id)
    _rendre_isole("Bibliothèque", rag_tab, store, user_id)


def page_lieux_hybrides() -> None:
    user_id = auth_screen()
    if not user_id:
        return
    store = _resolve_store(user_id)
    est_admin = _est_admin(store, user_id)
    _rendre_isole("Lieux hybrides", annuaire_tab, store, est_admin, user_id)


def page_administration() -> None:
    user_id = auth_screen()
    if not user_id:
        return
    store = _resolve_store(user_id)
    if not _est_admin(store, user_id):
        st.error("Cette page est réservée aux administrateurs.")
        return
    _rendre_isole("Administration", administration_tab, store, user_id)


# Même CSS que src/pages/3_Fiche.py. Volontairement dupliqué, pas importé
# d'un module : voir la note dans 3_Fiche.py.
_CSS_SANS_MENU = """<style>
[data-testid="stSidebar"], [data-testid="stSidebarCollapseButton"], [data-testid="stSidebarNav"],
[data-testid="stSidebarCollapsedControl"], [data-testid="stExpandSidebarButton"] { display: none !important; }
</style>"""


def _sur_page_partenaire() -> bool:
    """Vrai pour un lien partenaire (?partenaire=<code de campagne>). Un
    paramètre d'URL plutôt qu'un chemin (/partenaire) : il est lisible AVANT
    st.navigation() (st.context.url ne donne pas le chemin de la page), ce
    qui permet de ne construire, dans ce cas, QUE la page partenaire, en
    navigation masquée — aucun menu, et aucune entrée « Espace partenaire »
    dans le menu des autres visiteurs."""
    return bool(st.query_params.get("partenaire"))


def _deconnecter() -> None:
    clear_session_cookie()
    for key in ("user_id", "user_email", "otp_sent_to", "cookie_restore_failed",
                "use_admin_store", "supabase_client"):
        st.session_state.pop(key, None)
    st.session_state["just_logged_out"] = True
    st.rerun()


def _statut_fenetre(campagne) -> str:
    from datetime import datetime, timezone

    from src.db.store import _parse_dt

    maintenant = datetime.now(timezone.utc)
    debut, fin = _parse_dt(campagne.date_debut), _parse_dt(campagne.date_fin)
    if debut and debut > maintenant:
        return "à venir"
    if fin and fin < maintenant:
        return "clôturée"
    return "en cours"


def partenaire_tab(store, user_id: str) -> None:
    """Page partenaire d'une campagne : questions, répondants et données
    collectées, en lecture seule. Accès réservé aux emails inscrits par un
    admin pour CETTE campagne (voir _formulaire_acces_partenaires), comparés
    à l'email VÉRIFIÉ par la connexion (code à usage unique) — ou à un admin."""
    from src.acces_partenaires import campagne_demandee, campagnes_visibles

    admin_store = _admin_store_or_error()
    if admin_store is None:
        return
    email = st.session_state.get("user_email") or ""
    est_admin = _est_admin(store, user_id)
    visibles = campagnes_visibles(admin_store, email, est_admin)

    col_titre, col_compte = st.columns([5, 1])
    with col_compte:
        st.caption(email)
        if st.button(t("sidebar.logout"), key="partenaire_logout", use_container_width=True):
            _deconnecter()
        # Un admin voit par défaut la vue complète (email de compte des
        # répondants, réponses confidentielles, contributeurs bloqués) ;
        # l'option lui permet de vérifier exactement ce que voit un partenaire.
        voir_comme_partenaire = est_admin and st.toggle(
            "Voir comme un partenaire", key="admin_voir_comme_partenaire",
        )
    vue_partenaire = not est_admin or voir_comme_partenaire

    code = st.query_params.get("partenaire")
    campagne = campagne_demandee(visibles, code)
    if campagne is None:
        if code or not visibles:
            with col_titre:
                st.warning(
                    f"Aucune campagne n'est accessible avec l'adresse {email} à ce lien. "
                    "Si vous êtes partenaire, demandez à l'équipe Space2 d'inscrire cette adresse "
                    "pour la campagne concernée."
                )
        if not visibles:
            return
        if len(visibles) == 1 and not code:
            campagne = visibles[0]
        else:
            campagne = st.selectbox(
                "Campagne", visibles, index=None, format_func=lambda c: c.titre,
                placeholder="Choisir une campagne", key="partenaire_choix_campagne",
            )
            if campagne is None:
                return

    with col_titre:
        st.title(campagne.titre)
        st.caption(
            f"Du {campagne.date_debut[:10]} au {campagne.date_fin[:10]} · {_statut_fenetre(campagne)} · "
            f"{len(campagne.champ_ids)} questions"
        )
    if campagne.description:
        st.markdown(campagne.description)

    onglet_repondants, onglet_questions = st.tabs(["Répondants et réponses", "Questions"])
    with onglet_repondants:
        if vue_partenaire:
            st.caption("Une ligne par personne ayant répondu dans le cadre de cette campagne. Les réponses "
                       "marquées confidentielles par les répondants ne sont pas affichées.")
        else:
            acces = admin_store.list_acces_partenaires(campagne.id)
            st.info(
                "Vue complète (admin) : email de compte des répondants et réponses confidentielles "
                "inclus. Partenaires ayant accès : " + (", ".join(acces) if acces else "aucun pour l'instant")
                + "."
            )
        _tableau_repondants_campagne(
            admin_store, campagne.champ_ids, vue_partenaire=vue_partenaire,
            nom_fichier=f"repondants_{campagne.code or 'campagne'}.xlsx", campagne_id=campagne.id,
        )
    with onglet_questions:
        for i, cid in enumerate(campagne.champ_ids, start=1):
            st.markdown(f"**{i}. {field_label(cid)}**")
            options = _options_question(cid)
            if options:
                st.caption(options)
        st.download_button(
            "Exporter les questions (PDF)", data=_export_campagne_pdf(campagne),
            file_name=f"questions_{campagne.code or 'campagne'}.pdf", mime="application/pdf",
            key="partenaire_export_pdf",
        )


def page_partenaire() -> None:
    # Sans menu dès l'écran de connexion (même logique que page_entretien
    # sur lien direct) : un partenaire n'a accès qu'à cette page.
    st.markdown(_CSS_SANS_MENU, unsafe_allow_html=True)
    user_id = auth_screen()
    if not user_id:
        return
    store = _resolve_store(user_id)
    _rendre_isole("Espace partenaire", partenaire_tab, store, user_id)


def main():
    # Administration est une page comme les autres (rendue dans la zone
    # principale, pas coincée dans la colonne étroite de la barre latérale —
    # un expander y suffisait pour un lien, pas pour des formulaires entiers)
    # mais reléguée à sa propre section de navigation, séparée de la section
    # principale, plutôt que mélangée à Compléter l'histoire / Bibliothèque /
    # Lieux hybrides — visible seulement pour un admin déjà identifié.
    #
    # Ce "sondage" d'admin AVANT st.navigation() peut être en retard d'un
    # rerun sur le tout premier passage d'une session (même limite que pour
    # le bloc compte plus bas) : la section Administration n'apparaît qu'au
    # rerun suivant la connexion, jamais avant.
    pages = {
        "": [
            st.Page("pages/0_Accueil.py", title=t("nav.accueil"), icon="🏡", default=True),
            st.Page(page_entretien, title=t("nav.entretien"), icon="📝", url_path="entretien"),
            st.Page(page_bibliotheque, title=t("nav.bibliotheque"), icon="📚", url_path="bibliotheque"),
            st.Page(page_lieux_hybrides, title=t("nav.lieux_hybrides"), icon="🏘️", url_path="lieux-hybrides"),
            st.Page("pages/1_Observatoire.py", title=t("nav.observatoire"), icon="📊"),
            st.Page("pages/2_Portfolio.py", title=t("nav.portfolio"), icon="✨"),
            # url_path explicite en minuscule : sans lui, Streamlit dérive la
            # route du nom de fichier ("Fiche", majuscule) alors que le lien
            # généré par le bouton "🔗 Partager" (voir plus bas, /fiche en
            # minuscule) est construit à la main — le mélange des deux
            # produisait un "Page not found" sur CHAQUE lien de partage
            # envoyé, la route réelle ("/Fiche") ne correspondant jamais à
            # l'URL distribuée ("/fiche").
            st.Page("pages/3_Fiche.py", title=t("nav.fiche"), icon="🔗", url_path="fiche"),
        ],
    }
    user_id_sonde = st.session_state.get("user_id")
    if user_id_sonde and _est_admin(_resolve_store(user_id_sonde), user_id_sonde):
        pages[t("nav.compte")] = [
            st.Page(page_administration, title=t("nav.administration"), icon="⚙️", url_path="administration"),
        ]

    sur_page_partenaire = _sur_page_partenaire()
    # Lien direct vers l'entretien ou une enquête (ex. depuis troistiers.space) : aucun menu de
    # navigation, ni barre latérale — la personne ne voit que l'entretien.
    entree_directe = bool(st.query_params.get("campagne") or st.query_params.get("entretien") == "general"
                          or st.session_state.get("_mode_entree_directe"))
    if sur_page_partenaire:
        pg = st.navigation([st.Page(page_partenaire, title="Espace partenaire", icon="🤝", default=True)],
                           position="hidden")
    else:
        pg = st.navigation(pages, position="hidden" if entree_directe else "sidebar")
    # Détecte un changement d'onglet (pas juste un rerun causé par un widget
    # à l'intérieur du même onglet) : sert à repartir d'une Bibliothèque
    # vierge à chaque fois qu'on y revient depuis un autre onglet, plutôt que
    # de laisser la conversation en cours affichée indéfiniment (elle reste
    # accessible via "Vos conversations" si besoin) — voir page_bibliotheque().
    page_vient_de_changer = st.session_state.get("_derniere_page_active") != pg.url_path
    st.session_state["_page_vient_de_changer"] = page_vient_de_changer
    st.session_state["_derniere_page_active"] = pg.url_path
    # Le caractère "collant" de _mode_entree_directe (session_state, voir
    # _mode_entree_directe_actif) ne doit valoir que pour la session
    # ininterrompue sur l'onglet Entretien ouvert via lien direct — pas pour
    # le reste de la session Streamlit (qui survit à la navigation entre
    # onglets, contrairement à un rechargement classique). Dès qu'on quitte
    # l'onglet Entretien, on efface le drapeau : y revenir ensuite SANS
    # paramètre d'URL (navigation normale depuis Accueil ou la barre
    # latérale) retrouve alors le menu et le titre standard, conformément à
    # "uniquement sur lien direct, pas si le chemin est suivi depuis
    # l'accueil". Signalé concrètement : le menu restait masqué sur Accueil
    # après être passé par un lien de campagne plus tôt dans la session.
    if pg.url_path != "entretien":
        st.session_state.pop("_mode_entree_directe", None)
    pg.run()

    # Barre latérale "compte" : rendue après pg.run() (pas avant), pour que
    # user_id reflète bien ce que la page sélectionnée vient de résoudre via
    # auth_screen() sur CE passage — le lire avant pg.run() affichait un
    # instant sans bouton "Se déconnecter" ni email, le temps d'un rerun de
    # rattrapage (LOCAL_DEV_AUTOLOGIN notamment, qui ne force pas de rerun).
    user_id = st.session_state.get("user_id")
    if user_id and not sur_page_partenaire and not st.session_state.get("_mode_entree_directe"):
        with st.sidebar:
            if st.session_state.get("use_admin_store"):
                st.warning(t("sidebar.admin_local_mode"))
            st.caption(t("sidebar.connected_as", email=st.session_state.get("user_email") or user_id))
            if st.button(t("sidebar.logout"), use_container_width=True):
                _deconnecter()


if __name__ == "__main__":
    main()
