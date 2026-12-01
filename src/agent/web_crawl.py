"""Recherche web complémentaire, trois usages :

1. Le site externe déclaré d'UN lieu (lieu_derive.lien_externe, alimenté
   notamment par l'import CommunECter) : extrait ce que les réponses au
   questionnaire ne couvrent pas encore, capturé en note libre pour ce lieu
   — même mécanisme que les imports CSV/CommunECter.
2. Une connaissance générale, transverse, pas rattachée à un lieu (un
   article de la base de connaissances Trois-Tiers, une page trouvée par un
   admin sur un sujet donné) : versée directement dans l'index vectoriel
   (ChromaDB), cherchable tout de suite par la Bibliothèque — pas de
   nouvelle table SQL, le vecteur embeddé EST le stockage (même mécanisme
   que le bouton "🧠 Nourrir l'intelligence" de la Bibliothèque, voir
   `ajouter_connaissance`).
3. Une recherche web ponctuelle PENDANT l'entretien (`rechercher_web`,
   API Brave Search) quand un lieu est inconnu à la fois des réponses déjà
   données et de la base de connaissances interne (voir
   `rechercher_connaissances_existantes` dans collecte_tools.py) — pour ne
   jamais faire repartir un répondant de zéro sur une info trouvable en une
   recherche. Nécessite BRAVE_SEARCH_API_KEY (payant au-delà d'un crédit
   mensuel offert) ; dégrade silencieusement en liste vide si absent, cette
   capacité reste optionnelle.

1 et 2 restent toujours déclenchés manuellement depuis l'admin (jamais en
tâche de fond automatique) : un site web réel est plus lent et plus gros
qu'un texte déjà en base, et sa structure est imprévisible — mieux vaut que
quelqu'un supervise plutôt qu'un cron qui échoue silencieusement sur des
sites variés.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

import requests
from bs4 import BeautifulSoup

from ..db.store import Store
from ..ingest.loaders import SUPPORTED_TEXT_SUFFIXES, extract_text
from .usage import log_usage

NOTE_SECTION_CRAWL = "crawl_site_lieu"
TIMEOUT_S = 15
MAX_TEXTE_BRUT = 8000  # caractères — borne le coût du prompt d'extraction
USER_AGENT = "Mozilla/5.0 (compatible; lieux-hybrides-territoires/1.0; +https://troistiers.space)"
BRAVE_SEARCH_URL = "https://api.search.brave.com/res/v1/web/search"


def rechercher_web(requete: str, max_resultats: int = 3) -> list:
    """Recherche web publique via l'API Brave Search — renvoie une liste de
    {titre, url, description}, ou une liste vide si BRAVE_SEARCH_API_KEY
    n'est pas configuré ou en cas d'erreur réseau. Jamais d'exception : cette
    capacité reste un bonus ponctuel pendant l'entretien (une piste à faire
    confirmer par le répondant, voir la règle dédiée dans collecte_agent.
    SYSTEM_PROMPT), jamais un prérequis pour continuer sans elle."""
    api_key = os.environ.get("BRAVE_SEARCH_API_KEY")
    if not api_key:
        return []
    try:
        response = requests.get(
            BRAVE_SEARCH_URL,
            params={"q": requete, "count": max_resultats},
            headers={"Accept": "application/json", "X-Subscription-Token": api_key},
            timeout=TIMEOUT_S,
        )
        response.raise_for_status()
        data = response.json()
    except Exception:
        return []
    resultats = (data.get("web") or {}).get("results") or []
    return [
        {"titre": r.get("title", ""), "url": r.get("url", ""), "description": r.get("description", "")}
        for r in resultats[:max_resultats]
    ]


PROMPT_EXTRACTION = """Voici du texte brut concernant un tiers-lieu nommé « {nom_lieu} »,
transmis via {source_label}.

TEXTE :
{texte}

Résume en quelques phrases factuelles ce que ce texte apprend sur ce lieu et qui pourrait
compléter un questionnaire (activités concrètes, statut juridique ou forme d'organisation
mentionnés, horaires, contact, actualités, partenaires cités...). Ignore le texte de navigation,
les mentions de cookies, le footer générique si présents. Si le texte n'apporte rien de
substantiel, réponds exactement "RIEN_D_UTILE" sans rien ajouter d'autre. Réponds en français,
en texte simple (pas de markdown), 3-6 phrases maximum."""

PROMPT_EXTRACTION_GENERAL = """Voici du texte brut transmis via {source_label}, à verser dans la
base de connaissances générale de la plateforme "Lieux hybrides et territoires" (pas rattaché à
un lieu précis).

TEXTE :
{texte}

Résume en quelques phrases factuelles ce que ce texte apporte comme savoir réutilisable pour
l'écosystème des tiers-lieux (méthode, retour d'expérience, ressource, dispositif, cadre
juridique ou de financement, contact ou réseau utile...). Ignore le texte de navigation, les
mentions de cookies, le footer générique si présents. Si le texte n'apporte rien de substantiel,
réponds exactement "RIEN_D_UTILE" sans rien ajouter d'autre. Réponds en français, en texte
simple (pas de markdown), 3-8 phrases maximum."""

# Articles publics de la base de connaissances Odoo de Trois-Tiers
# (troistiers.space/knowledge/article/<id>), capturés depuis le sommaire
# public (troistiers.space/knowledge/article/108, section "Section
# publique") le 2026-09-15 — pas d'API de découverte automatique trouvée
# (le sommaire se charge côté client via un appel dont les paramètres
# exacts n'ont pas pu être reconstitués ; chaque article, lui, est bien
# rendu côté serveur et directement récupérable). À rafraîchir à la main si
# de nouveaux articles sont ajoutés d'ici là.
ARTICLES_TROIS_TIERS_IDS = [
    108, 211, 212, 213, 215, 205, 223, 81, 58, 88, 89, 90, 91, 92, 217, 222, 219, 93, 97, 94, 95,
    96, 49, 206, 208, 103, 104, 105, 107, 106, 109, 110, 111, 112, 115, 210, 114, 140, 141, 143,
    142, 144, 145, 147, 149, 150, 151, 152, 153, 154, 113, 159, 160, 161, 146, 162, 163, 164, 165,
    116, 117, 46, 118, 119, 120, 121, 122, 123, 126, 127, 128, 129, 130, 131, 132, 133, 194, 134,
    135, 136, 137, 138, 196, 221, 192, 101, 125, 99, 156, 157, 158, 193, 124, 98, 167, 139, 168,
    169, 170, 171, 100, 102, 197, 191, 190, 220, 173, 179, 176, 175, 177, 180, 181, 182, 183, 184,
    185, 186, 187, 188, 195, 199, 209, 224, 225, 178,
]
TROIS_TIERS_ARTICLE_URL = "https://www.troistiers.space/knowledge/article/{id}"


_GOOGLE_DOCS_RE = re.compile(r"^https?://docs\.google\.com/document/d/([a-zA-Z0-9_-]+)")


def _normaliser_url(url: str) -> str:
    """Un lien Google Docs tel que copié depuis la barre d'adresse (.../edit)
    ne renvoie qu'une coquille JS vide sans être connecté à Google — donnait
    à tort "rien d'exploitable" pour un document par ailleurs public. Son
    export texte brut (.../export?format=txt), lui, est accessible sans
    authentification dès que le document est partagé au moins en lecture —
    pas de vrai contenu récupéré si le document n'est PAS partagé (Google
    répond alors par une page de connexion, filtrée comme les autres pages
    sans substance).

    Ajoute aussi "https://" si absent : "www.maferme.be" collé tel quel
    (sans http/https) fait lever une ValueError explicite à requests plutôt
    que d'être récupéré — un répondant ou un admin qui colle un domaine nu
    ne pense pas forcément à préciser le protocole."""
    url = url.strip()
    if url and not re.match(r"^https?://", url, re.IGNORECASE):
        url = f"https://{url}"
    m = _GOOGLE_DOCS_RE.match(url)
    if m:
        return f"https://docs.google.com/document/d/{m.group(1)}/export?format=txt"
    return url


DOCX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _extraire_depuis_octets(contenu: bytes, suffix: str) -> str:
    """Écrit `contenu` dans un fichier temporaire et en extrait le texte via
    ingest.loaders — même extraction que pour un fichier déposé via
    st.file_uploader (voir extraire_texte_fichier)."""
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
        tmp.write(contenu)
        tmp.flush()
        return extract_text(Path(tmp.name))


def _telecharger_public(url: str) -> tuple:
    """(octets, type de contenu, url finale) : http(s) vers un site public, redirections vérifiées, 8 Mo au plus."""
    from ..api.bibliotheque_api import telecharger
    return telecharger(url)


def _texte_brut_url(url: str) -> str:
    """Texte brut d'une URL, paragraphes déjà séparés par une ligne vide, quel
    que soit son type de contenu réel : PDF/docx via l'extraction dédiée
    (pypdf/python-docx) ; page web via BeautifulSoup (chaque ligne visible
    devient un paragraphe). Un type de contenu binaire non pris en charge
    (image, archive, audio...) lève une erreur explicite plutôt que d'être
    parsé comme du HTML — vécu : un lien vers un PDF de 20 Mo, sa réponse
    brute (le PDF binaire) interprétée telle quelle comme du HTML faute de
    détection, avait produit environ 24 500 passages de charabia binaire lors
    de l'ajout à la base de connaissances, saturant l'API d'embedding et le
    stockage vectoriel pendant de longues minutes pour un résultat inutilisable."""
    url = _normaliser_url(url)
    # Téléchargement sûr (même garde que la bibliothèque, src/api/bibliotheque_api.telecharger) : http(s) vers un
    # site PUBLIC seulement, redirections vérifiées une à une, 8 Mo au plus. Sans elle, un lien donné à l'agent
    # (analyser_lien, rechercher_web) pouvait lui faire lire une adresse du réseau interne du serveur.
    contenu, content_type, url = _telecharger_public(url)
    chemin = url.split("?")[0].lower()

    if content_type == "application/pdf" or chemin.endswith(".pdf"):
        return _extraire_depuis_octets(contenu, ".pdf")
    if content_type == DOCX_CONTENT_TYPE or chemin.endswith(".docx"):
        return _extraire_depuis_octets(contenu, ".docx")
    if content_type and not (content_type.startswith("text/") or content_type == "application/xhtml+xml"):
        raise ValueError(
            f"Type de contenu non pris en charge pour ce lien ({content_type or 'inconnu'}) — "
            "formats gérés : page web, PDF, docx. Pour un autre format, déposez le fichier directement."
        )

    soup = BeautifulSoup(contenu.decode("utf-8", errors="replace"), "html.parser")
    for tag in soup(["script", "style", "nav", "footer", "noscript"]):
        tag.decompose()
    texte = soup.get_text(separator="\n")
    lignes = [re.sub(r"[ \t]+", " ", l).strip() for l in texte.split("\n")]
    return "\n\n".join(l for l in lignes if l)


def fetch_page_text(url: str) -> str:
    """Récupère le texte d'une page ou d'un document (hors script/style/nav/
    footer pour une page web), nettoyé des espaces superflus. Lève une
    exception explicite en cas d'échec réseau/HTTP ou de type de contenu non
    pris en charge, plutôt que de renvoyer un texte vide ou du charabia
    silencieusement."""
    texte = re.sub(r"\s+", " ", _texte_brut_url(url)).strip()
    return texte[:MAX_TEXTE_BRUT]


def fetch_page_text_complet(url: str) -> str:
    """Comme fetch_page_text, mais SANS tronquer à MAX_TEXTE_BRUT — nécessaire
    à chunk_text pour découper correctement. À réserver à l'ingestion d'un
    document long (rapport, guide) : fetch_page_text seule, en résumant en
    quelques phrases un texte tronqué à 8000 caractères, avait réduit un
    rapport de 179 000 caractères documentant 23 accompagnements individuels
    à un unique paragraphe global — perdant l'essentiel du détail."""
    return _texte_brut_url(url)


def extraire_texte_fichier(uploaded_file) -> str:
    """Texte brut d'un fichier déposé via st.file_uploader (txt/docx/pdf) —
    réutilise l'extraction déjà écrite pour l'ingestion admin (loaders.py),
    qui travaille sur un chemin disque, via un fichier temporaire (l'objet
    Streamlit n'est qu'un buffer en mémoire, sans chemin réel)."""
    suffix = Path(uploaded_file.name).suffix.lower()
    if suffix not in SUPPORTED_TEXT_SUFFIXES:
        raise ValueError(f"Format non supporté : {suffix} (formats acceptés : "
                          f"{', '.join(sorted(SUPPORTED_TEXT_SUFFIXES))})")
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=True) as tmp:
        tmp.write(uploaded_file.getvalue())
        tmp.flush()
        return extract_text(Path(tmp.name))


def extraire_essentiel(store: Store, tiers_lieu_id: str, nom_lieu: str, texte_brut: str,
                        source_label: str, client=None) -> str:
    """Étape commune à toutes les sources (site web, fichier déposé, texte
    collé) : extrait via un appel LLM léger (Haiku) ce qu'un texte brut
    apporte de substantiel sur un lieu. Renvoie le résumé, ou une chaîne vide
    si rien d'exploitable — ne sauvegarde rien elle-même, laissé à l'appelant
    (note libre pour le scan admin, tour de conversation pour l'entretien)."""
    from anthropic import Anthropic

    texte_brut = (texte_brut or "").strip()[:MAX_TEXTE_BRUT]
    if not texte_brut:
        return ""

    client = client or Anthropic(timeout=30.0)
    response = client.messages.create(
        model="claude-haiku-4-5",
        max_tokens=500,
        messages=[{"role": "user", "content": PROMPT_EXTRACTION.format(
            nom_lieu=nom_lieu, source_label=source_label, texte=texte_brut,
        )}],
    )
    try:
        log_usage(store, "crawl_extraction", "claude-haiku-4-5", response.usage, tiers_lieu_id)
    except Exception:
        # La télémétrie de coût ne doit jamais faire échouer une extraction
        # par ailleurs réussie (vécu : une contrainte Postgres pas encore à
        # jour sur ce type d'appel a fait planter toute la fonctionnalité
        # côté admin ET entretien — voir migration_005).
        pass
    resume = "".join(b.text for b in response.content if b.type == "text").strip()
    if not resume or "RIEN_D_UTILE" in resume:
        return ""
    return resume


def extraire_essentiel_general(store: Store, texte_brut: str, source_label: str, client=None) -> str:
    """Variante de `extraire_essentiel` pour une connaissance générale, pas
    rattachée à un lieu — même mécanique (Haiku léger, "RIEN_D_UTILE" si rien
    de substantiel), prompt différent (pas de "tiers-lieu nommé X", un savoir
    réutilisable par l'écosystème plutôt qu'un fait sur un lieu précis)."""
    from anthropic import Anthropic

    texte_brut = (texte_brut or "").strip()[:MAX_TEXTE_BRUT]
    if not texte_brut:
        return ""

    client = client or Anthropic(timeout=30.0)
    response = client.messages.create(
        model="claude-haiku-4-5",
        max_tokens=600,
        messages=[{"role": "user", "content": PROMPT_EXTRACTION_GENERAL.format(
            source_label=source_label, texte=texte_brut,
        )}],
    )
    try:
        log_usage(store, "crawl_extraction", "claude-haiku-4-5", response.usage, None)
    except Exception:
        pass
    resume = "".join(b.text for b in response.content if b.type == "text").strip()
    if not resume or "RIEN_D_UTILE" in resume:
        return ""
    return resume


def ajouter_connaissance(store: Store, texte_brut: str, source_label: str,
                          doc_type: str = "connaissance_bibliotheque", client=None) -> str:
    """Extrait l'essentiel de `texte_brut` puis le verse directement dans
    l'index vectoriel (embeddé, cherchable tout de suite par
    search_knowledge_base) — pas de lieu à sélectionner, pas de note libre.
    Renvoie un statut lisible ("ajoute" / "rien_d_utile" / "erreur: ..."),
    même convention que `extraire_et_enregistrer`, pour ne jamais interrompre
    un scan groupé sur un texte individuel en échec."""
    import uuid
    from datetime import datetime, timezone

    from .embeddings import VoyageEmbedder
    from .vectorstore import get_vectorstore

    resume = extraire_essentiel_general(store, texte_brut, source_label, client=client)
    if not resume:
        return "rien_d_utile"
    try:
        embedder = VoyageEmbedder()
        embedding = embedder.embed_documents([resume])[0]
        get_vectorstore().upsert(
            ids=[f"connaissance_{uuid.uuid4()}"],
            embeddings=[embedding],
            documents=[resume],
            metadatas=[{
                "doc_type": doc_type, "source_file": source_label,
                "date_ajout": datetime.now(timezone.utc).isoformat(),
            }],
        )
    except Exception as exc:
        return f"erreur: {type(exc).__name__}: {exc}"
    return "ajoute"


def ajouter_connaissance_longue(store: Store, texte_complet: str, source_label: str,
                                 doc_type: str = "connaissance_bibliotheque") -> dict:
    """Découpe `texte_complet` en chunks (même mécanisme que l'indexation
    des documents déposés dans data/raw/, voir ingest/chunking.py) et les
    embedde tels quels, sans résumé intermédiaire. Contrairement à
    `ajouter_connaissance` (pensée pour une page web courte, réduite à
    quelques phrases), celle-ci préserve le détail d'un document long —
    vécu : un rapport de 179 000 caractères documentant 23 accompagnements
    individuels distincts, réduit par l'autre chemin à un unique paragraphe
    global, avait perdu tout le détail nominatif par lieu. Renvoie
    {"chunks": n} ou {"erreur": ...}."""
    from datetime import datetime, timezone
    from hashlib import sha256

    from ..ingest.chunking import chunk_text
    from .embeddings import VoyageEmbedder
    from .vectorstore import get_vectorstore

    texte_complet = (texte_complet or "").strip()
    if not texte_complet:
        return {"chunks": 0}

    chunks = chunk_text(texte_complet, metadata={
        "doc_type": doc_type, "source_file": source_label,
        "date_ajout": datetime.now(timezone.utc).isoformat(),
    })
    if not chunks:
        return {"chunks": 0}
    try:
        embedder = VoyageEmbedder()
        embeddings = embedder.embed_documents([c.text for c in chunks])
        # Id stable par source + position : ré-ingérer le même lien met à
        # jour ses chunks (upsert) plutôt que d'en créer des doublons.
        source_hash = sha256(source_label.encode("utf-8")).hexdigest()[:12]
        ids = [f"connaissance_longue_{source_hash}_{c.metadata['chunk_index']}" for c in chunks]
        get_vectorstore().upsert(
            ids=ids, embeddings=embeddings,
            documents=[c.text for c in chunks], metadatas=[c.metadata for c in chunks],
        )
    except Exception as exc:
        return {"erreur": f"{type(exc).__name__}: {exc}"}
    return {"chunks": len(chunks)}


def dernier_ajout_connaissance(doc_type: str) -> str | None:
    """Date (ISO) du document le plus récent de ce doc_type dans l'index
    vectoriel, ou None si la base de connaissances est vide pour ce
    doc_type — pour afficher "dernier scan" côté admin sans avoir à tenir
    un état séparé (la date est déjà portée par chaque document)."""
    from .vectorstore import get_vectorstore

    try:
        metadatas = get_vectorstore().get_metadatas({"doc_type": doc_type})
    except Exception:
        return None
    dates = [m["date_ajout"] for m in metadatas if m.get("date_ajout")]
    return max(dates) if dates else None


def crawler_trois_tiers(store: Store, client=None, callback=None) -> dict:
    """Scanne tous les articles connus de la base de connaissances publique
    Trois-Tiers (ARTICLES_TROIS_TIERS_IDS) et verse ce qui est substantiel
    dans la base de connaissances générale. `callback(i, total, titre_ou_url)`
    optionnel, appelé avant chaque page (pour une barre de progression côté
    admin). Ne lève jamais pour une page individuelle en échec."""
    resultats = {"ajoutes": 0, "rien_d_utile": 0, "erreurs": []}
    total = len(ARTICLES_TROIS_TIERS_IDS)
    for i, article_id in enumerate(ARTICLES_TROIS_TIERS_IDS):
        url = TROIS_TIERS_ARTICLE_URL.format(id=article_id)
        if callback:
            callback(i, total, url)
        try:
            texte_brut = fetch_page_text(url)
        except Exception as exc:
            resultats["erreurs"].append(f"{url} : {type(exc).__name__}: {exc}")
            continue
        statut = ajouter_connaissance(store, texte_brut, f"la base de connaissances Trois-Tiers ({url})",
                                       doc_type="connaissance_trois_tiers", client=client)
        if statut == "ajoute":
            resultats["ajoutes"] += 1
        elif statut == "rien_d_utile":
            resultats["rien_d_utile"] += 1
        else:
            resultats["erreurs"].append(f"{url} : {statut}")
    return resultats


def extraire_et_enregistrer(store: Store, tiers_lieu_id: str, contributeur_id: str,
                             nom_lieu: str, url: str, client=None) -> str:
    """Récupère la page, en extrait ce qui est substantiel, et l'enregistre
    directement en note libre. Renvoie un statut lisible ("enregistre" /
    "rien_d_utile" / "erreur: ...") plutôt que de lever pour une page
    individuelle en échec — un site indisponible ne doit jamais interrompre
    le scan des autres lieux (voir l'appelant, qui boucle sur tous les
    lieux). Utilisé par le scan groupé admin ; l'entretien passe plutôt par
    `extraire_essentiel` pour injecter le résumé dans la conversation."""
    try:
        texte_brut = fetch_page_text(url)
    except Exception as exc:
        return f"erreur: {type(exc).__name__}: {exc}"

    resume = extraire_essentiel(store, tiers_lieu_id, nom_lieu, texte_brut, f"le site web ({url})", client=client)
    if not resume:
        return "rien_d_utile"

    store.save_free_text_note(
        tiers_lieu_id, contributeur_id, NOTE_SECTION_CRAWL,
        f"Extrait du site web du lieu ({url}) :\n\n{resume}",
    )
    return "enregistre"


NOTE_SECTION_ADMIN = "note_admin"
_URL_SIMPLE_RE = re.compile(r"^(https?://)?[\w.-]+\.[a-zA-Z]{2,}(/\S*)?$")


def ressemble_a_une_url(texte: str) -> bool:
    """Distingue un lien collé (pas d'espace, forme domaine.tld[/chemin])
    d'une info libre tapée par un admin — pour router automatiquement vers
    l'extraction depuis une page (si lien) ou l'enregistrement direct en
    note (si texte), sans lui demander de préciser lequel."""
    texte = (texte or "").strip()
    return bool(texte) and " " not in texte and "\n" not in texte and bool(_URL_SIMPLE_RE.match(texte))


def ajouter_info_lieu_admin(store: Store, tiers_lieu_id: str, nom_lieu: str, user_id: str, texte: str,
                            client=None) -> dict:
    """Ajoute une info admin sur CE lieu, depuis la fiche (pas l'entretien) :
    si `texte` ressemble à un lien, le récupère et en extrait l'essentiel
    (même pipeline léger que `analyser_lien`/le scan admin, voir
    `extraire_essentiel`) ; sinon l'enregistre tel quel. Dans les deux cas,
    enregistré comme note libre ; le lien externe du lieu n'est posé que
    s'il n'y en a pas déjà un (jamais écrasé — voir la même règle dans
    `collecte_tools.analyser_lien`). Renvoie {"statut": "note_directe" |
    "lien_analyse" | "rien_d_utile" | "erreur", "resume"?, "erreur"?}."""
    from ..questionnaire.schema import Role

    contributeur = store.get_or_create_contributeur(user_id, tiers_lieu_id, Role.AUTRE.value)
    if not ressemble_a_une_url(texte):
        store.save_free_text_note(tiers_lieu_id, contributeur.id, NOTE_SECTION_ADMIN, texte.strip())
        return {"statut": "note_directe"}

    url = texte.strip()
    try:
        texte_brut = fetch_page_text(url)
    except Exception as exc:
        return {"statut": "erreur", "erreur": f"{type(exc).__name__}: {exc}"}
    resume = extraire_essentiel(store, tiers_lieu_id, nom_lieu, texte_brut, f"le lien transmis ({url})", client=client)
    if not resume:
        return {"statut": "rien_d_utile"}
    store.save_free_text_note(
        tiers_lieu_id, contributeur.id, NOTE_SECTION_CRAWL,
        f"Extrait du lien transmis par un admin ({url}) :\n\n{resume}",
    )
    derive = store.get_lieu_derive(tiers_lieu_id)
    if derive and not derive.lien_externe:
        store.update_lieu_derive_liens(tiers_lieu_id, lien_externe=url, photo_url=derive.photo_url)
    return {"statut": "lien_analyse", "resume": resume}
