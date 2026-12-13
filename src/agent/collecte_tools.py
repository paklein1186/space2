"""Tools Claude pour l'agent de collecte : démarrage/reprise de session,
lecture de la section courante (déjà résolue), sauvegarde des réponses et
des notes libres. Toute la logique conditionnelle est déléguée à
`questionnaire.resolver` — l'agent ne voit jamais le schéma brut.

La progression (module courant, section courante, sections déjà terminées)
est chargée depuis la session persistée à l'initialisation, ce qui permet une
reprise exacte après interruption — voir `db.store.SessionEntretien`.
"""

from __future__ import annotations

import html
import re
import unicodedata
from typing import Optional

from ..db.store import SessionEntretien, Store
from ..questionnaire.resolver import (
    country_code_for,
    field_is_active,
    next_incomplete_section,
    next_module,
    resolve_section_fields,
    section_is_complete,
)
from ..questionnaire.campagne_gestionnaires import CHAMPS_A_CONFIRMER_PAR_CODE
from ..questionnaire.schema import (
    QUESTIONNAIRE, FieldType, Role, all_fields, get_field, get_module, get_section,
)

PRIORITY_MODULE_ID = "__priorite__"

# Champs de campagne qui recoupent une donnée déjà connue ailleurs sur le
# lieu (ex. "pitch" d'une campagne demande essentiellement la même chose que
# description_courte, déjà répondue pour la plupart des lieux importés) —
# chaque entrée indique où chercher un brouillon avant de poser la question à
# froid. Vécu concrètement : l'agent restitue un résumé riche en ouverture de
# conversation ("Pour resituer : ...", voir _resume_ouverture dans
# collecte_agent.py) puis, plusieurs tours plus tard, repose quand même ce
# même contenu comme question neuve — la règle générique de SYSTEM_PROMPT
# ("recoupe avec le résumé reçu en ouverture") existe déjà mais, mêlée à
# beaucoup d'autres consignes et à distance de plusieurs tours de l'ouverture,
# n'est pas fiable. Porter le brouillon directement DANS le champ renvoyé par
# get_current_section (voir brouillon_connu plus bas) le rend disponible au
# bon moment, sans compter sur un rappel à longue distance.
CHAMPS_AVEC_BROUILLON_CONNU = {"pitch": "description_courte"}

# Repli générique (campagne sans message_cloture propre) et rappel fixe
# toujours ajouté après — constantes plutôt qu'en dur dans
# _section_cloture_campagne : réutilisées telles quelles par l'export admin
# des campagnes (voir app.py), pour que l'export montre le texte EXACT que
# l'agent restituerait, jamais une approximation qui pourrait diverger.
MESSAGE_CLOTURE_GENERIQUE = "Merci, vous avez répondu à toutes les questions prioritaires de cette campagne."
CODA_CLOTURE_CAMPAGNE = (
    " Vous pouvez aussi continuer à compléter votre fiche au-delà de ces questions — ça "
    "nous aide à mieux cerner vos obstacles et défis, pour vous acheminer les ressources "
    "pertinentes au plus vite. La Bibliothèque peut aussi être utile pour creuser le "
    "secteur et découvrir des exemples inspirants."
)

# Équivalent pour le mode "besoins" (voir _section_cloture_priorite) — sans
# cloture dédiée ici, get_current_section retombait silencieusement, une
# fois les champs de diagnostic_besoins_futurs épuisés, sur la progression
# normale du questionnaire complet : la conversation "basculait" en
# entretien classique sans transition ni consentement du répondant, qui
# n'avait demandé que de lister ses besoins actuels (vécu concrètement).
# Le message propose explicitement d'arrêter là OU de continuer, pour que
# la suite reste un choix du répondant plutôt qu'un enchaînement automatique.
MESSAGE_CLOTURE_BESOINS = "Merci, vos besoins actuels sont enregistrés et visibles dans l'Annuaire."
CODA_CLOTURE_BESOINS = (
    " On peut s'arrêter là pour aujourd'hui, ou continuer à compléter le reste de la fiche du "
    "lieu (histoire, activités, gouvernance, modèle économique...) si vous avez un peu de temps "
    "— ça nous aide à mieux cerner vos obstacles et à vous orienter vers les bonnes ressources. "
    "Vous préférez continuer maintenant, ou on s'arrête là pour l'instant ?"
)


TYPES_CHOIX_RAPIDE = {"boolean", "single_choice", "multi_choice", "scale_1_5"}


def champs_choix_rapide(section: Optional[dict]) -> list:
    """Questions à proposer dans le panneau de sélection rapide (cases à
    cocher, boutons) pour une section renvoyée par get_current_section.

    En mode campagne, l'agent pose les questions dans l'ordre reçu : le
    panneau ne montre que la PREMIÈRE question restante, et seulement si
    c'est une question à choix. Avant, il montrait la première question à
    choix de la liste, même quand l'agent posait une question ouverte placée
    avant elle — le répondant voyait alors les cases d'une question pas
    encore posée (fréquent dans une enquête qui alterne questions ouvertes
    et grilles)."""
    fields = (section or {}).get("fields", [])
    if (section or {}).get("module_id") == PRIORITY_MODULE_ID:
        return fields[:1] if fields and fields[0]["type"] in TYPES_CHOIX_RAPIDE else []
    return [f for f in fields if f["type"] in TYPES_CHOIX_RAPIDE]


def texte_intro_campagne(campagne) -> str:
    """Titre + description d'UNE campagne, tels qu'injectés dans l'intro que
    l'agent reçoit (voir CollecteToolHandler._intro_campagnes_actives) —
    fonction pure pour être réutilisable par l'export admin des campagnes
    sans construire un handler complet."""
    return f"{campagne.titre}. {campagne.description}" if campagne.description else campagne.titre

# Sigles/abréviations du jargon tiers-lieux fréquemment employés à l'oral
# mais absents tels quels des libellés du schéma (qui les épellent en
# toutes lettres) — sans ça, un recouvrement de mots simple ne peut jamais
# relier "ETP" à "équivalents temps plein", exactement le cas qui a motivé
# cet outil (un effectif mentionné en passant, jamais rattaché au bon champ).
_SYNONYMES_CHAMPS = {
    "etp": "equivalent temps plein effectif salarie",
    "ca": "chiffre affaires",
    "asbl": "association sans but lucratif statut juridique",
    "scic": "societe cooperative interet collectif statut juridique",
    "scop": "societe cooperative participative statut juridique",
}


def _cle_option(texte: str) -> str:
    return " ".join(texte.split()).casefold()


_UNICODE_ECHAPPE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _nettoyer_texte(texte: str) -> str:
    """Entités HTML ("&gt;") et séquences unicode échappées ("Propri\\u00e9taire")
    décodées — deux formes vues en base, écrites telles quelles par l'agent."""
    texte = html.unescape(texte)
    return _UNICODE_ECHAPPE.sub(lambda m: chr(int(m.group(1), 16)), texte)


def _decouper_choix_multiples(texte: str, canoniques: dict) -> list:
    """Un choix multiple arrivé en texte ("Location, Prestations") plutôt
    qu'en liste. On ne découpe pas bêtement sur les virgules : plusieurs
    options en contiennent elles-mêmes ("… (production, transformation,
    distribution)"). On repère d'abord chaque option présente dans le texte
    (la plus longue d'abord), puis le reste éventuel devient un élément libre.

    Une option n'est reconnue que comme mot(s) entier(s) : vécu, l'option
    « Hébergement » était extraite du mot « hébergements » d'une réponse
    libre, laissant un « s » orphelin dans le reste. Le reste garde aussi
    sa casse d'origine (seule la comparaison ignore la casse)."""
    reste = " ".join(texte.split())
    trouvees = []
    for cle in sorted(canoniques, key=len, reverse=True):
        if not cle:
            continue
        motif = re.compile(r"(?<!\w)" + re.escape(cle) + r"(?!\w)", re.IGNORECASE)
        if motif.search(reste):
            trouvees.append(canoniques[cle])
            reste = motif.sub(" ", reste)
    ordre = list(canoniques.values())
    trouvees.sort(key=ordre.index)
    reste = re.sub(r"^[\s,;/\-–•]+|[\s,;/\-–•]+$", "", re.sub(r"(\s*[,;]\s*)+", ", ", reste)).strip()
    if not trouvees:
        return [texte.strip()]
    if reste and re.search(r"\w{3,}", reste):
        trouvees.append(reste)
    return trouvees


def _canonicaliser_valeur(field, valeur):
    """Nettoie une valeur avant enregistrement, pour qu'elle soit stockée sous
    la forme attendue par son type de champ :
    - texte : entités HTML et unicode échappé décodés (vécu : "&gt; 75%" au
      lieu de "> 75%", "Propri\\u00e9taire" au lieu de "Propriétaire") ;
    - choix unique / multiple : recalage sur l'orthographe exacte de l'option
      quand seuls la casse ou les espaces diffèrent ;
    - choix multiple reçu en texte : converti en liste ; choix unique reçu en
      liste d'un élément : ramené à cet élément ;
    - échelle 1-5 reçue en texte ("4") : convertie en entier.
    Une valeur qui ne correspond à aucune option est gardée telle quelle
    (réponse "Autre" précisée, par ex.) — jamais rejetée, pour ne pas bloquer
    l'entretien."""
    if isinstance(valeur, str):
        valeur = _nettoyer_texte(valeur)
    elif isinstance(valeur, list):
        valeur = [_nettoyer_texte(v) if isinstance(v, str) else v for v in valeur]

    if field is None:
        return valeur
    if field.type == FieldType.SCALE_1_5 and isinstance(valeur, str) and valeur.strip().isdigit():
        return int(valeur.strip())
    if field.options is None:
        return valeur
    options = field.options if isinstance(field.options, list) else [
        o for liste in field.options.values() for o in liste]
    canoniques = {_cle_option(o): o for o in options}

    def recaler(v):
        return canoniques.get(_cle_option(v), v) if isinstance(v, str) else v

    if field.type == FieldType.MULTI_CHOICE and isinstance(valeur, str):
        valeur = _decouper_choix_multiples(valeur, canoniques)
    if field.type == FieldType.SINGLE_CHOICE and isinstance(valeur, list) and len(valeur) == 1:
        valeur = valeur[0]
    if isinstance(valeur, list):
        return [recaler(v) for v in valeur]
    return recaler(valeur)


def _normaliser(texte: str) -> str:
    """Minuscules, accents retirés, sigles courants développés — pour que le
    recouvrement de mots dans find_matching_field ne dépende pas d'une
    orthographe ou d'une casse exactement identique entre la question posée
    à l'agent et le libellé du champ."""
    sans_accents = unicodedata.normalize("NFKD", texte.lower()).encode("ascii", "ignore").decode()
    mots = sans_accents.split()
    developpes = []
    for m in mots:
        developpes.append(m)
        if m in _SYNONYMES_CHAMPS:
            developpes.append(_SYNONYMES_CHAMPS[m])
    return " ".join(developpes)

TOOL_DEFINITIONS = [
    {
        "name": "get_current_section",
        "description": (
            "Renvoie la section actuellement à traiter dans l'entretien (titre, "
            "introduction, et la liste des questions actives pour ce répondant "
            "précis — déjà filtrées selon son rôle, le pays du lieu, et les "
            "réponses déjà données). Appeler ce tool au début de la conversation "
            "et après chaque changement de section. Le champ 'milieu', quand une "
            "adresse belge est déjà connue, peut porter une clé 'suggestion' "
            "(commune + milieu probable d'après des données officielles) — "
            "toujours une proposition à faire confirmer, jamais à poser comme un "
            "fait acquis."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "save_answer",
        "description": (
            "Enregistre la réponse d'un champ du schéma pour ce répondant. "
            "N'appeler que pour un champ effectivement retourné par "
            "get_current_section. Après l'appel, vérifier si la section est "
            "complète (le résultat l'indique) avant de continuer."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "champ_id": {"type": "string", "description": "id exact du champ, tel que renvoyé par get_current_section"},
                "valeur": {"description": "valeur donnée par le répondant (texte, nombre, booléen, ou liste pour un choix multiple)"},
                "confidentiel": {"type": "boolean", "description": "true si le répondant souhaite que cette donnée reste confidentielle (par défaut la valeur par défaut du champ s'applique)"},
            },
            "required": ["champ_id", "valeur"],
        },
    },
    {
        "name": "save_free_text_note",
        "description": (
            "Capture un témoignage, une anecdote ou un ressenti qui sort du "
            "cadre des champs structurés du schéma — à utiliser librement dès "
            "que le répondant partage quelque chose d'intéressant qui ne rentre "
            "dans aucun champ précis."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "texte": {"type": "string"},
                "section_id": {
                    "type": "string",
                    "description": (
                        "section en cours, si pertinent. Utiliser \"bonne_pratique\" à la place "
                        "quand le texte capturé est un retour d'expérience concret et réutilisable "
                        "par un autre lieu (montage financier, partenariat, dispositif de "
                        "gouvernance...), plutôt qu'une anecdote générique."
                    ),
                },
            },
            "required": ["texte"],
        },
    },
    {
        "name": "find_matching_field",
        "description": (
            "Cherche si une information donnée SPONTANÉMENT par le répondant, en dehors du fil "
            "normal de la section en cours (une donnée précise glissée en passant pendant qu'il "
            "parle d'autre chose — un effectif, une date, un statut, un montant), correspond à un "
            "champ précis du schéma, même hors de la section en cours. Renvoie une courte liste de "
            "champs candidats (id + libellé) dont le libellé se rapproche des mots-clés donnés. "
            "N'appeler QUE pour vérifier une correspondance sur une info déjà donnée — jamais pour "
            "explorer le schéma ou décider quoi demander ensuite (get_current_section reste la "
            "seule source pour ça). Si un champ correspond clairement, enregistre-le avec "
            "save_answer (ça fonctionne même hors section en cours) en plus, si pertinent, d'une "
            "note libre pour le contexte qualitatif qui ne rentre dans aucun champ."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "mots_cles": {
                    "type": "string",
                    "description": "quelques mots décrivant le sujet de l'info (ex. \"nombre d'ETP\", \"date d'ouverture\")",
                },
            },
            "required": ["mots_cles"],
        },
    },
    {
        "name": "lire_notes_du_lieu",
        "description": (
            "Relit ce qui est déjà enregistré sur CE lieu en dehors du questionnaire structuré "
            "(imports CSV/CommunECter, saisies admin, pages web déjà scannées) — à appeler UNE FOIS, "
            "tôt dans l'entretien. But : ne jamais reposer à froid une question dont la réponse "
            "apparaît déjà dans ces notes, même si elle n'a pas encore été enregistrée comme réponse "
            "structurée. Chaque extrait reste une SUGGESTION à faire confirmer, jamais un fait imposé "
            "ni enregistré directement : présente-le comme \"Vous décriviez [X] — ça reste exact, ou "
            "vous ajouteriez/changeriez quelque chose ?\" et enregistre avec save_answer ce que le "
            "répondant confirme ou corrige, jamais la note telle quelle sans validation explicite. "
            "Rien dans les notes ? Dis simplement que tu pars de zéro, sans insister."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "rechercher_connaissances_existantes",
        "description": (
            "Cherche si quelque chose est déjà documenté sur CE lieu dans la base de connaissances "
            "de la plateforme (articles Trois-Tiers, rapports déposés par des admins, retours "
            "d'expérience d'autres entretiens) — à appeler UNE FOIS, tôt dans l'entretien, dès que "
            "le nom du lieu est connu. Renvoie les 3 passages les plus proches par similarité "
            "sémantique, MÊME s'ils ne parlent pas vraiment de ce lieu (recherche non filtrée) — "
            "c'est à toi de juger si un extrait renvoyé parle bien de CE lieu précis avant de t'en "
            "servir : un nom de lieu très générique ou un extrait qui parle visiblement d'autre "
            "chose ne doit jamais être présenté. Un extrait pertinent reste une SUGGESTION à faire "
            "confirmer, jamais un fait imposé ni enregistré directement : présente-le comme "
            "\"d'après nos données, ... — c'est bien ça ?\" et enregistre ce que le répondant "
            "confirme ou corrige avec save_answer, pas la suggestion telle quelle. Rien de "
            "pertinent ? Dis simplement que tu pars de zéro pour ce lieu, sans insister ni "
            "réessayer avec d'autres mots-clés."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "nom_lieu": {"type": "string", "description": "nom du lieu tel que donné par le répondant"},
            },
            "required": ["nom_lieu"],
        },
    },
    {
        "name": "rechercher_web",
        "description": (
            "Recherche sur le web public (au-delà de la plateforme) — à utiliser avec parcimonie, "
            "typiquement quand `rechercher_connaissances_existantes` n'a rien donné de pertinent ET "
            "qu'une information basique manque encore (adresse, site du lieu). Renvoie jusqu'à 3 "
            "résultats (titre, url, extrait) — des pistes à examiner et proposer au répondant pour "
            "CONFIRMATION, jamais des faits à enregistrer directement : n'invente jamais une "
            "adresse précise à partir d'un simple extrait de résultat, demande toujours "
            "confirmation avant `save_answer`. Peut renvoyer une liste vide (recherche non "
            "disponible, ou rien de pertinent) — dans ce cas, continue normalement en posant la "
            "question au répondant, sans réessayer avec d'autres mots-clés."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "requete": {
                    "type": "string",
                    "description": "requête de recherche, ex. \"Ma Ferme tiers-lieu Belgique\"",
                },
            },
            "required": ["requete"],
        },
    },
    {
        "name": "analyser_lien",
        "description": (
            "Récupère et analyse une page web pertinente pour CE lieu que le répondant a partagée "
            "dans la conversation (site du lieu, dépôt git, page OpenCollective, fiche MoviLab...) — "
            "pas une recherche, une page dont l'URL est déjà connue. Renvoie ce que la page apporte "
            "de substantiel (resume vide si rien d'exploitable, ex. page de connexion ou erreur). "
            "Le lien et le résumé sont aussi enregistrés automatiquement (note libre, et lien "
            "externe du lieu si aucun n'est encore connu) : pas besoin d'appeler save_free_text_note "
            "en plus pour ça. N'appeler qu'une fois par lien partagé, jamais en boucle."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL exacte partagée par le répondant"},
                "nom_lieu": {"type": "string", "description": "nom du lieu tel que donné par le répondant"},
            },
            "required": ["url", "nom_lieu"],
        },
    },
    {
        "name": "quitter_campagne",
        "description": (
            "À appeler si le répondant ne souhaite pas participer à la campagne "
            "prioritaire en cours, ou exprime des doutes à ce sujet. Met fin à "
            "la campagne pour cet entretien : la suite se fait en entretien classique."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "proposer_guilde_ctg",
        "description": (
            "Enregistre la réponse du répondant à la proposition de créer une guilde "
            "Changethegame pour ce lieu (animer son collectif, mettre en vitrine ses "
            "connexions territoriales et compétences) — appelle ce tool UNE FOIS avec "
            "`accepte=true` si le répondant dit oui, `accepte=false` s'il décline ou "
            "hésite. N'appelle ce tool qu'après avoir explicitement posé la question, "
            "jamais pour supposer une réponse."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"accepte": {"type": "boolean"}},
            "required": ["accepte"],
        },
    },
    {
        "name": "skip_optional_module",
        "description": (
            "À appeler si le répondant décline explicitement de continuer avec "
            "le module optionnel proposé (Impact ou Diagnostic). Passe à la "
            "suite ou termine l'entretien s'il n'y a plus de module."
        ),
        "input_schema": {
            "type": "object",
            "properties": {"module_id": {"type": "string", "enum": ["impact", "diagnostic"]}},
            "required": ["module_id"],
        },
    },
]


class CollecteToolHandler:
    """Lie les tools ci-dessus à une session concrète (lieu + contributeur + rôle).

    La progression est initialisée depuis `session` (chargée par
    `store.get_or_start_session`), pas recalculée par déduction — c'est ce qui
    garantit une reprise exacte, y compris pour une section dont tous les
    champs seraient optionnels (qui serait sinon considérée "complète" à tort
    dès qu'on la regarde)."""

    def __init__(self, store: Store, tiers_lieu_id: str, contributeur_id: str, session: SessionEntretien, role: Role,
                 mode_entretien: str = "histoire", campagne_id: Optional[str] = None):
        self.store = store
        self.tiers_lieu_id = tiers_lieu_id
        self.contributeur_id = contributeur_id
        self.session_id = session.id
        self.role = role
        self.mode_entretien = mode_entretien
        # Campagne choisie explicitement par le répondant (bouton dédié ou
        # lien direct ?campagne=..., voir app.py) quand plusieurs campagnes
        # sont actives en même temps — restreint _compute_priority_field_ids/
        # _intro_campagnes_actives/_section_cloture_campagne à CETTE seule
        # campagne au lieu de les fusionner toutes. None (mode "campagne"
        # choisi alors qu'une seule campagne est active, ou mode "besoins") =
        # comportement historique, pas de restriction.
        self.campagne_id = campagne_id
        self._module_id: Optional[str] = session.module_courant
        self._section_id: Optional[str] = session.section_courante
        self._completed_section_ids: set = set(session.completed_sections or [])
        if self._module_id is None:
            self._enter_module(QUESTIONNAIRE[0].id, persist=False)
        # Champs de campagnes prioritaires actives (recensement ciblé avec
        # fenêtre temporelle, configuré par un admin) : proposés avant la
        # progression normale du questionnaire, tant qu'il en reste
        # d'inactif pour ce contributeur. Recalculé une fois par session
        # (pas besoin de suivre l'évolution des campagnes en cours de route).
        self._priority_field_ids: list = self._compute_priority_field_ids()
        # Choix explicite du répondant en début d'entretien ("Rendre visible
        # des besoins actuels") : mêmes champs que la section diagnostic
        # normale (aucune duplication de schéma), juste proposés en premier
        # via le même mécanisme de section synthétique que les campagnes —
        # pas un chemin de code séparé.
        if mode_entretien == "besoins":
            besoins_section = get_section("diagnostic", "diagnostic_besoins_futurs")
            besoins_ids = [f.id for f in (besoins_section.fields if besoins_section else [])
                           if f.id not in self._priority_field_ids]
            self._priority_field_ids = besoins_ids + self._priority_field_ids
        self._priority_active: bool = bool(self._priority_field_ids)
        # Le message de clôture de campagne (voir _section_cloture_campagne)
        # ne doit être montré qu'une seule fois par session, même si
        # get_current_section est rappelé plusieurs fois après l'épuisement
        # de la file prioritaire.
        self._cloture_affichee: bool = False
        # Questions "libre::" (collées par un admin, hors schéma) répondues
        # pendant CETTE session — sans schéma derrière, get_answers() ne les
        # verra jamais (réponse capturée en note libre, pas en reponses
        # structurées), donc rien d'autre ne marque qu'elles sont déjà
        # traitées d'un appel à l'autre.
        self._libres_repondues: set = set()
        # Champs déjà connus pour le lieu (import, entretien précédent) que
        # la campagne fait CONFIRMER plutôt que sauter (voir
        # CHAMPS_A_CONFIRMER_PAR_CODE) : ils restent à poser tant qu'aucune
        # réponse n'a été donnée DANS la campagne — y compris lors d'une
        # session précédente, d'où la lecture en base.
        self._champs_a_confirmer: set = set()
        self._champs_confirmes: set = set()
        if self.mode_entretien == "campagne":
            campagnes = self._campagnes_actives_pertinentes()
            for c in campagnes:
                self._champs_a_confirmer |= set(CHAMPS_A_CONFIRMER_PAR_CODE.get(c.code or "", ()))
            if self._champs_a_confirmer:
                self._champs_confirmes = self.store.get_champs_repondus_en_campagne(
                    self.tiers_lieu_id, [c.id for c in campagnes])

    def campagne_completion(self) -> Optional[dict]:
        """% de complétion du formulaire de campagne prioritaire en cours —
        None si le mode n'est pas "campagne" ou qu'aucune campagne n'est
        active, pour que l'appelant n'affiche une barre de progression que
        quand elle porte sur un formulaire borné et concret. Pour
        l'entretien général ("histoire"/"besoins"), le % équivalent calculé
        sur tout le schéma (126 questions) n'a pas de ligne d'arrivée
        naturelle et se lit comme décourageant plutôt qu'utile — pas affiché
        du tout dans ce cas plutôt que d'induire en erreur sur ce qu'il
        mesure. Seuls les champs actuellement actifs comptent dans le total
        (même logique que resolver.completion_stats) : un champ de suivi
        conditionnel pas encore débloqué ne doit pas pénaliser le score."""
        if self.mode_entretien != "campagne" or not self._priority_field_ids:
            return None
        answers = self._current_answers()
        total = 0
        repondus = 0
        for champ_id in self._priority_field_ids:
            if not champ_id.startswith("libre::"):
                f = get_field(champ_id)
                if f is None or not field_is_active(f, answers, self.role):
                    continue
            total += 1
            if self._priority_field_done(champ_id, answers):
                repondus += 1
        if total == 0:
            return None
        return {"total": total, "repondus": repondus, "pourcentage": round(100 * repondus / total)}

    def _campagnes_actives_pertinentes(self) -> list:
        """Campagnes actives à prendre en compte : toutes si le répondant n'a
        pas choisi une campagne précise (mode "besoins", ou "campagne" choisi
        alors qu'une seule était active), restreint à CELLE choisie sinon —
        voir self.campagne_id. Une campagne choisie qui ne serait plus active
        (expirée/supprimée entre le choix et maintenant) donne une liste vide
        plutôt qu'un repli silencieux sur toutes les autres."""
        actives = self.store.get_active_campagnes_prioritaires()
        if self.campagne_id:
            return [c for c in actives if c.id == self.campagne_id]
        return actives

    def _compute_priority_field_ids(self) -> list:
        # Seul le mode "campagne" (choix explicite du répondant : bouton,
        # liste des campagnes en cours ou lien direct) pousse des questions
        # de campagne. L'entretien général ("histoire") et le mode "besoins"
        # n'en poussent aucune — avant, toutes les campagnes actives étaient
        # glissées en tête de l'entretien général, ce qui imposait une
        # campagne à quelqu'un qui n'avait rien demandé.
        if self.mode_entretien != "campagne":
            return []
        ids: list = []
        for campagne in self._campagnes_actives_pertinentes():
            for champ_id in campagne.champ_ids:
                if champ_id in ids:
                    continue
                if champ_id.startswith("libre::") or get_field(champ_id) is not None:
                    ids.append(champ_id)
        return ids

    def _current_answers(self) -> dict:
        return self.store.get_answers(self.tiers_lieu_id, self.contributeur_id)

    def _brouillon_connu(self, champ_id: str, answers: dict) -> Optional[str]:
        """Texte déjà connu pour CE lieu qui répond essentiellement à la même
        question que `champ_id` (voir CHAMPS_AVEC_BROUILLON_CONNU) — cherché
        d'abord dans les réponses structurées déjà enregistrées (le plus
        fiable, explicitement validé par un répondant), puis en repli dans le
        résumé synthétisé (lieu_derive.donnees['resume'], génération
        automatique moins sûre mais mieux que rien)."""
        if champ_id in self._champs_a_confirmer and champ_id not in self._champs_confirmes:
            valeur = answers.get(champ_id)
            if valeur not in (None, "", []):
                return ", ".join(map(str, valeur)) if isinstance(valeur, list) else str(valeur)
            return None
        champ_source = CHAMPS_AVEC_BROUILLON_CONNU.get(champ_id)
        if not champ_source:
            return None
        valeur = answers.get(champ_source)
        if valeur:
            return str(valeur)
        derive = self.store.get_lieu_derive(self.tiers_lieu_id)
        if derive and derive.donnees.get("resume"):
            return derive.donnees["resume"]
        return None

    def _country_code(self, answers: Optional[dict] = None) -> Optional[str]:
        """Accepte des réponses déjà chargées pour éviter une requête Supabase
        par appel — vécu : dans `_priority_section`, un appel sans paramètre
        par champ de campagne (jusqu'à 24) multipliait par 24 le nombre de
        requêtes `get_answers` d'un seul `get_current_section`, mesuré à
        plus de 3s pour une campagne KA122 (25 requêtes au lieu d'une)."""
        if answers is None:
            answers = self._current_answers()
        return country_code_for(answers.get("pays"))

    def _persist_progress(self, statut: str = "en_cours") -> None:
        self.store.update_session_progress(
            self.session_id, self._module_id, self._section_id,
            sorted(self._completed_section_ids), statut=statut,
        )

    def _enter_module(self, module_id: str, persist: bool = True) -> None:
        """Positionne la session sur la première section active et non terminée
        de ce module (ou aucune section si le module est déjà entièrement fait)."""
        self._module_id = module_id
        answers = self._current_answers()
        section = next_incomplete_section(
            get_module(module_id), answers, self.role, self._country_code(answers), self._completed_section_ids,
            seed=self.contributeur_id,
        )
        self._section_id = section.id if section else None
        if persist:
            self._persist_progress()

    def _priority_field_done(self, champ_id: str, answers: dict) -> bool:
        """Une question "libre::" (collée par un admin, hors schéma) n'a pas
        de champ structuré derrière : sa réponse part en note libre et ne
        peut donc pas être détectée via `answers` — on la suit nous-mêmes,
        pour la session en cours seulement (voir _libres_repondues)."""
        if champ_id.startswith("libre::"):
            return champ_id in self._libres_repondues
        if champ_id in self._champs_a_confirmer and champ_id not in self._champs_confirmes:
            return False
        return answers.get(champ_id) is not None

    def _section_cloture_priorite(self) -> dict:
        """Section synthétique à un seul passage (zéro champ), renvoyée une
        fois que la file prioritaire active ("campagne" ou "besoins") vient
        d'être entièrement répondue. En mode "campagne", `intro` combine le
        message propre à la campagne (configuré par l'admin) ou un repli
        générique, plus un rappel fixe : continuer à nourrir sa fiche aide à
        mieux cerner les obstacles du lieu pour lui acheminer les bonnes
        ressources, et la Bibliothèque peut inspirer par l'exemple. En mode
        "besoins", `self.campagne_id` est None (pas une vraie campagne
        choisie) donc `_campagnes_actives_pertinentes()` renverrait TOUTES
        les campagnes actives sans rapport avec ce diagnostic — message
        dédié à la place (MESSAGE_CLOTURE_BESOINS/CODA_CLOTURE_BESOINS), qui
        propose explicitement d'arrêter là ou de continuer vers le
        questionnaire complet plutôt que d'y basculer sans transition."""
        if self.mode_entretien == "besoins":
            texte_cloture = MESSAGE_CLOTURE_BESOINS + CODA_CLOTURE_BESOINS
            section_title = "Besoins enregistrés"
        else:
            campagnes = [c for c in self._campagnes_actives_pertinentes() if c.message_cloture]
            message = campagnes[0].message_cloture if campagnes else MESSAGE_CLOTURE_GENERIQUE
            texte_cloture = message + CODA_CLOTURE_CAMPAGNE
            section_title = "Campagne terminée"
        return {
            "module_id": PRIORITY_MODULE_ID, "module_title": "Collecte prioritaire", "module_optional": False,
            "section_id": PRIORITY_MODULE_ID, "section_title": section_title,
            "intro": texte_cloture, "fields": [],
            # Marqueur dédié, distinct de "intro" (un champ que l'agent voit
            # sur toute section, facilement traité comme un simple élément de
            # contexte parmi d'autres) : un indicateur de haut niveau, plus
            # difficile à manquer qu'une inférence sur fields vide + module_id
            # — voir la consigne dédiée dans SYSTEM_PROMPT (vécu : sans ce
            # marqueur explicite, l'agent passait régulièrement à autre chose,
            # ex. une question en attente, sans jamais restituer ce message).
            "cloture_campagne": True,
            "a_dire_maintenant": texte_cloture,
        }

    def _priority_section(self) -> Optional[dict]:
        """Section synthétique construite à la volée à partir des campagnes
        prioritaires actives — pas une modification du schéma statique."""
        # Purge défensive : self._priority_field_ids est figé en mémoire pour
        # toute la durée de CETTE conversation (voir __init__), donc un champ
        # retiré du schéma PENDANT qu'une conversation est déjà ouverte (ex.
        # rgpd/image retirés de KA122) resterait sinon dans la liste — sans
        # cette purge, s'il se trouve être le seul restant à un instant donné,
        # il ferait croire à tort que la campagne est terminée (get_field
        # renvoie None, silencieusement ignoré plus bas, `fields` resterait
        # vide alors que d'autres vraies questions pourraient suivre).
        self._priority_field_ids = [
            cid for cid in self._priority_field_ids
            if cid.startswith("libre::") or get_field(cid) is not None
        ]
        answers = self._current_answers()
        restants = [cid for cid in self._priority_field_ids if not self._priority_field_done(cid, answers)]
        if not restants:
            cloture = self._priority_active and self.mode_entretien in ("campagne", "besoins") and not self._cloture_affichee
            self._priority_active = False
            if cloture:
                self._cloture_affichee = True
                return self._section_cloture_priorite()
            return None
        code_pays = self._country_code(answers)
        fields = []
        for champ_id in restants:
            if champ_id.startswith("libre::"):
                question = champ_id[len("libre::"):].strip()
                if not question:
                    continue
                fields.append({
                    "id": champ_id, "label": question, "type": "textarea",
                    "options": None, "required": False, "help_text": None, "max_choices": None,
                })
                continue
            f = get_field(champ_id)
            # field_is_active (pas juste allowed_for) : une campagne peut
            # référencer un champ dont la condition dépend d'un autre champ de
            # la même campagne (ex. une question de cadrage "oui/non" suivie
            # de champs de détail visibles seulement si la réponse est "oui")
            # — sans ce filtre, tous les champs de la campagne seraient
            # proposés d'un coup, condition ou pas.
            if f is None or not field_is_active(f, answers, self.role):
                continue
            champ = {
                "id": f.id, "label": f.label, "type": f.type.value,
                "options": f.resolved_options(code_pays),
                "required": f.required, "help_text": f.help_text, "max_choices": f.max_choices,
            }
            brouillon = self._brouillon_connu(f.id, answers)
            if brouillon:
                champ["brouillon_connu"] = brouillon
            fields.append(champ)
        if not fields:
            # Tout ce qui restait est devenu définitivement inactif (ex. une
            # condition jamais satisfaite, comme "participants" si dispo =
            # "Non") plutôt que répondu un par un — même traitement de
            # clôture que l'épuisement normal ci-dessus.
            cloture = self._priority_active and self.mode_entretien in ("campagne", "besoins") and not self._cloture_affichee
            self._priority_active = False
            if cloture:
                self._cloture_affichee = True
                return self._section_cloture_priorite()
            return None
        section = {
            "module_id": PRIORITY_MODULE_ID,
            "module_title": "Collecte prioritaire",
            "module_optional": False,
            "section_id": PRIORITY_MODULE_ID,
            "section_title": "Informations prioritaires du moment",
            "intro": (self._intro_campagnes_actives() if self.mode_entretien == "campagne"
                      else "Besoins actuels du lieu, choisis par le répondant en début d'entretien."),
            "fields": fields,
        }
        # Signal redondant, au niveau de la section plutôt que caché dans un
        # champ parmi d'autres (même principe que a_dire_maintenant pour la
        # clôture de campagne, déjà fiable dans ce code) — porte sur le
        # PROCHAIN champ à poser (le premier de la liste, l'agent procédant
        # un par un dans l'ordre reçu) : vécu qu'une consigne uniquement
        # rattachée au champ lui-même (brouillon_connu) n'était pas toujours
        # suivie, noyée parmi le reste du tool_result — ce marqueur de haut
        # niveau est plus difficile à manquer.
        premier_avec_brouillon = next((f for f in fields if f.get("brouillon_connu")), None)
        if premier_avec_brouillon and fields[0] is premier_avec_brouillon:
            section["prochaine_question_deja_en_partie_connue"] = {
                "champ_id": premier_avec_brouillon["id"],
                "brouillon": premier_avec_brouillon["brouillon_connu"],
            }
        return section

    def _intro_campagnes_actives(self) -> str:
        """Présentation explicite de la campagne (titre et description saisis
        par l'admin : objet, cibles, éligibilité), pour que l'agent puisse
        proposer clairement de participer — pas un simple « recensement ciblé »
        sans nom."""
        morceaux = [texte_intro_campagne(c) for c in self._campagnes_actives_pertinentes() if c.champ_ids]
        if not morceaux:
            return ("Un recensement ciblé est en cours en ce moment : ces informations sont "
                    "particulièrement utiles à collecter en priorité.")
        return "Campagne en cours : " + " ".join(morceaux)

    def get_current_section(self, _input: dict) -> dict:
        if self._priority_active:
            section = self._priority_section()
            if section is not None:
                return section
        if self._section_id is None:
            return self._advance_module(self._module_id)
        module = get_module(self._module_id)
        section = get_section(self._module_id, self._section_id)
        answers = self._current_answers()
        code_pays = self._country_code(answers)
        resolved = resolve_section_fields(section, answers, self.role, code_pays)
        # Un champ déjà répondu (par ce contributeur, ou par un précédent —
        # `answers` fusionne les deux) ne doit jamais être reproposé : l'agent
        # ne voit ici que ce qui reste réellement à demander.
        a_demander = [rf for rf in resolved if answers.get(rf.id) is None]
        if not a_demander and section_is_complete(section, answers, self.role, code_pays):
            # Tout est déjà répondu (reprise après interruption, ou lieu déjà
            # documenté par quelqu'un d'autre) : on avance directement plutôt
            # que de renvoyer une section sans aucune question à poser.
            self._completed_section_ids.add(self._section_id)
            next_section = next_incomplete_section(
                module, answers, self.role, code_pays, self._completed_section_ids,
                seed=self.contributeur_id,
            )
            if next_section:
                self._section_id = next_section.id
                self._persist_progress()
                return self.get_current_section({})
            return self._advance_module(self._module_id)
        champs = []
        for rf in a_demander:
            champ = {
                "id": rf.id,
                "label": rf.field.label,
                "type": rf.field.type.value,
                "options": rf.options,
                "required": rf.field.required,
                "help_text": rf.field.help_text,
                "max_choices": rf.field.max_choices,
            }
            if rf.id == "milieu" and answers.get("adresse"):
                # Suggestion à CONFIRMER par le répondant, jamais un
                # remplissage silencieux — voir degurba.py sur pourquoi
                # (tentative précédente par géocodage abandonnée pour avoir
                # écrit des valeurs fausses sans supervision).
                from ..degurba import suggerer_milieu
                suggestion = suggerer_milieu(answers["adresse"])
                if suggestion:
                    champ["suggestion"] = suggestion
            champs.append(champ)
        return {
            "module_id": self._module_id,
            "module_title": module.title,
            "module_optional": module.optional,
            "section_id": section.id,
            "section_title": section.title,
            "intro": section.intro,
            "fields": champs,
        }

    def save_answer(self, tool_input: dict) -> dict:
        champ_id = tool_input["champ_id"]
        valeur = _canonicaliser_valeur(get_field(champ_id), tool_input["valeur"])
        confidentiel = bool(tool_input.get("confidentiel", False))
        if champ_id.startswith("libre::"):
            # Question collée par un admin (campagne prioritaire), hors
            # schéma : pas de champ structuré pour la stocker, on la capture
            # comme une note libre plutôt qu'une réponse.
            question = champ_id[len("libre::"):].strip()
            texte = f"{question}\n→ {valeur}" if question else str(valeur)
            self.store.save_free_text_note(self.tiers_lieu_id, self.contributeur_id, PRIORITY_MODULE_ID, texte)
            self._libres_repondues.add(champ_id)
        else:
            # campagne_id : uniquement en mode "campagne" (jamais "histoire"/
            # "besoins") — sert à distinguer une réponse donnée ACTIVEMENT
            # dans le cadre de cette campagne d'un champ qui aurait déjà une
            # valeur par ailleurs (voir Store.save_answer / app.py::
            # _campagne_en_cours_pour_lieu).
            self.store.save_answer(
                self.tiers_lieu_id, self.contributeur_id, champ_id, valeur, confidentiel,
                campagne_id=self.campagne_id if self.mode_entretien == "campagne" else None,
            )
            # La présentation publique du lieu (seule envoyée à Changethegame) suit la réponse sans attendre la nuit.
            from .synthese_differee import planifier_synthese_publique
            planifier_synthese_publique(self.tiers_lieu_id)
            if champ_id in self._champs_a_confirmer:
                self._champs_confirmes.add(champ_id)
            if champ_id in ("pays", "region") and valeur:
                # Synchronise vers la fiche du lieu elle-même (tiers_lieux.pays/
                # region), pas seulement la réponse structurée — sans ça, un lieu
                # créé via l'entretien (pas importé) n'a jamais ces colonnes
                # renseignées : filtres Pays/Région de l'Annuaire inopérants pour
                # lui, alors même que la réponse existe bien (vécu : "Chateau du
                # Feÿ" invisible dès qu'un filtre pays était actif, malgré un
                # entretien complet). Même mécanisme que l'import CommunEcter/CSV,
                # simplement déclenché ici par l'entretien plutôt qu'un script.
                self.store.update_tiers_lieu(self.tiers_lieu_id, **{champ_id: valeur})
            elif champ_id == "adresse" and valeur:
                # Géocode l'adresse texte en lat/lon (Nominatim) et les pose
                # sur la fiche du lieu — sans ça, un lieu créé via l'entretien
                # n'a jamais de coordonnées (contrairement à un import
                # CommunEcter), donc n'apparaît jamais sur la carte de
                # l'Annuaire (vécu : aucun des lieux français, entrés
                # uniquement via l'entretien, n'avait de coordonnées). Ne
                # bloque jamais l'enregistrement de la réponse en cas d'échec
                # réseau ou d'adresse introuvable (geocoder_adresse renvoie
                # None plutôt que de lever).
                from ..geocoding import geocoder_adresse_detail
                pays_connu = self._current_answers().get("pays")
                detail = geocoder_adresse_detail(valeur, pays_connu)
                if detail:
                    self.store.update_tiers_lieu(
                        self.tiers_lieu_id, latitude=detail["latitude"], longitude=detail["longitude"],
                    )
                    # Commune / code postal (exposés à Changethegame) : mise à
                    # jour séparée et non bloquante — les colonnes n'existent
                    # qu'après migration_010.
                    try:
                        self.store.update_tiers_lieu(
                            self.tiers_lieu_id, commune=detail["commune"], code_postal=detail["code_postal"])
                    except Exception:
                        pass

        if self._priority_active and champ_id in self._priority_field_ids:
            section = self._priority_section()
            # section peut être None (épuisement normal) OU la section de
            # clôture à un seul passage (fields=[]) — dans les deux cas plus
            # rien à demander côté priorité, mais la clôture doit être
            # transmise telle quelle (elle porte le message) plutôt que
            # resollicitée via get_current_section, qui la sauterait
            # puisque _priority_active vient d'être mis à False par l'appel
            # ci-dessus.
            exhausted = section is None or not section["fields"]
            result = {"saved": True, "champ_id": champ_id, "section_complete": exhausted}
            if section is None:
                result["next_section"] = self.get_current_section({})
            elif not section["fields"]:
                result["next_section"] = section
            return result

        section = get_section(self._module_id, self._section_id)
        answers = self._current_answers()
        code_pays = self._country_code(answers)
        complete = section_is_complete(section, answers, self.role, code_pays)
        result = {"saved": True, "champ_id": champ_id, "section_complete": complete}
        if complete:
            self._completed_section_ids.add(self._section_id)
            next_section = next_incomplete_section(
                get_module(self._module_id), answers, self.role, code_pays, self._completed_section_ids,
                seed=self.contributeur_id,
            )
            if next_section:
                self._section_id = next_section.id
                self._persist_progress()
                result["next_section"] = self.get_current_section({})
            else:
                result.update(self._advance_module(self._module_id))
        else:
            self._persist_progress()
        return result

    def _advance_module(self, current_module_id: str) -> dict:
        nxt = next_module(current_module_id)
        if nxt is None:
            self._module_id = current_module_id
            self._section_id = None
            self._persist_progress(statut="terminee")
            return {"module_complete": True, "questionnaire_termine": True}
        self._enter_module(nxt.id)
        return {
            "module_complete": True,
            "next_module_proposed": {"id": nxt.id, "title": nxt.title, "optional": nxt.optional},
        }

    def save_free_text_note(self, tool_input: dict) -> dict:
        self.store.save_free_text_note(
            self.tiers_lieu_id, self.contributeur_id, tool_input.get("section_id"), tool_input["texte"]
        )
        return {"saved": True}

    def find_matching_field(self, tool_input: dict) -> dict:
        """Recherche par mots-clés (recouvrement de mots normalisés, pas
        d'embeddings — surdimensionné pour vérifier une correspondance
        ponctuelle) parmi TOUS les champs du schéma actifs pour ce rôle,
        indépendamment de la section en cours. Volontairement une recherche
        à la demande plutôt qu'exposer le schéma complet en continu : l'agent
        ne le consulte que quand une info semble correspondre à une question
        précise déjà connue, jamais pour explorer ce qui reste à demander."""
        # Longueur minimale 4 des deux côtés : sans elle, un mot très court
        # d'un libellé ("en", "la", "qui"...) matche comme sous-chaîne de
        # presque n'importe quel mot plus long de la requête, noyant les
        # vrais candidats sous des correspondances sans rapport.
        mots = {m for m in _normaliser(tool_input["mots_cles"]).split() if len(m) >= 4}
        candidats = []
        for _module, _section, f in all_fields():
            if not f.allowed_for(self.role):
                continue
            libelle_mots = {m for m in _normaliser(f.label).split() if len(m) >= 4}
            score = sum(
                2 if m == lm else (1 if len(m) >= 6 and len(lm) >= 6 and (m in lm or lm in m) else 0)
                for m in mots for lm in libelle_mots
            )
            if score > 0:
                candidats.append((score, f))
        candidats.sort(key=lambda t: t[0], reverse=True)
        return {
            "champs": [{"id": f.id, "label": f.label} for _score, f in candidats[:5]],
        }

    def lire_notes_du_lieu(self, _tool_input: dict) -> dict:
        """Notes libres de CE lieu uniquement (pas de recherche sémantique,
        pas d'appel réseau) — contrairement à rechercher_connaissances_existantes
        qui interroge l'index vectoriel de toute la plateforme. Budget de
        taille (LIMITE_CARACTERES) pour ne jamais faire exploser le contexte
        d'un lieu aux dizaines de notes thématiques (import BDTFL : jusqu'à 11
        notes par lieu)."""
        LIMITE_CARACTERES = 4000
        extraits = []
        total = 0
        for n in self.store.get_free_text_notes(self.tiers_lieu_id):
            texte = (n.get("texte") or "").strip()
            if not texte:
                continue
            morceau = texte[:600]
            if total + len(morceau) > LIMITE_CARACTERES:
                break
            extraits.append({"source": n.get("section_id") or "conversationnel", "extrait": morceau})
            total += len(morceau)
        return {"extraits": extraits}

    def rechercher_connaissances_existantes(self, tool_input: dict) -> dict:
        """Recherche sémantique (Voyage + Chroma, même index que la
        Bibliothèque) sur le nom du lieu dans TOUTE la base de connaissances
        — articles Trois-Tiers, rapports déposés, bonnes pratiques d'autres
        entretiens. But : éviter qu'un répondant reparte de zéro pour un
        lieu déjà documenté ailleurs sur la plateforme, sans jamais imposer
        cette info (voir la règle dédiée dans collecte_agent.SYSTEM_PROMPT —
        toujours une suggestion à confirmer). Dégrade en liste vide si
        VOYAGE_API_KEY n'est pas configuré ou en cas d'erreur réseau : ce
        croisement reste un bonus, jamais un prérequis pour continuer
        l'entretien."""
        try:
            from .embeddings import VoyageEmbedder
            from .vectorstore import get_vectorstore

            embedder = VoyageEmbedder()
            embedding = embedder.embed_query(tool_input["nom_lieu"])
            hits = get_vectorstore().query(embedding, top_k=3)
        except Exception:
            return {"resultats": []}
        # Pas de seuil numérique sur la distance : l'échelle réelle rendue
        # par Chroma/Voyage n'est pas une similarité cosinus bornée [0,1]
        # exploitable telle quelle (une correspondance exacte peut afficher
        # une distance proche de 1, pas de 0) — un seuil arbitraire écartait
        # à tort de vrais résultats pertinents. Les k plus proches sont
        # toujours renvoyés ; c'est à l'agent de juger si le texte renvoyé
        # parle vraiment de CE lieu avant de le présenter (voir la règle
        # dédiée dans collecte_agent.SYSTEM_PROMPT).
        return {
            "resultats": [
                {"source": h["metadata"].get("source_file", "source inconnue"), "extrait": h["text"]}
                for h in hits
            ],
        }

    def analyser_lien(self, tool_input: dict) -> dict:
        """Récupère et résume une page dont le répondant a donné l'URL
        (site web, git, OpenCollective, MoviLab...) — même pipeline léger
        (Haiku) que le panneau "Transmettre une source" de l'entretien et le
        scan admin (voir web_crawl.extraire_essentiel), mais déclenché
        depuis la conversation elle-même plutôt qu'un widget séparé. Le
        résumé est systématiquement capturé en note libre, et le lien posé
        comme `lien_externe` du lieu s'il n'y en a pas déjà un (pas de
        lieu_derive pour ce lieu, ex. tout début d'entretien ? le lien
        n'est alors pas encore mémorisé — seule la note l'est, sans
        bloquer l'entretien pour autant)."""
        from .web_crawl import NOTE_SECTION_CRAWL, extraire_essentiel, fetch_page_text

        url = tool_input["url"].strip()
        try:
            texte_brut = fetch_page_text(url)
        except Exception as exc:
            return {"resume": "", "erreur": f"{type(exc).__name__}: {exc}"}

        resume = extraire_essentiel(self.store, self.tiers_lieu_id, tool_input["nom_lieu"], texte_brut,
                                    f"le lien transmis ({url})")
        if not resume:
            return {"resume": "", "enregistre": False}

        self.store.save_free_text_note(
            self.tiers_lieu_id, self.contributeur_id, NOTE_SECTION_CRAWL,
            f"Extrait du lien transmis par le répondant ({url}) :\n\n{resume}",
        )
        lien_externe_pose = False
        try:
            derive = self.store.get_lieu_derive(self.tiers_lieu_id)
            if derive and not derive.lien_externe:
                self.store.update_lieu_derive_liens(self.tiers_lieu_id, lien_externe=url,
                                                     photo_url=derive.photo_url)
                lien_externe_pose = True
        except Exception:
            pass  # bonus, jamais bloquant pour la note déjà enregistrée
        return {"resume": resume, "enregistre": True, "lien_externe_pose": lien_externe_pose}

    def rechercher_web(self, tool_input: dict) -> dict:
        """Recherche web publique (API Brave Search) — voir web_crawl.
        rechercher_web pour la dégradation silencieuse si non configuré."""
        from .web_crawl import rechercher_web as _rechercher_web

        return {"resultats": _rechercher_web(tool_input["requete"])}

    def quitter_campagne(self, _tool_input: dict) -> dict:
        self._priority_active = False
        self._cloture_affichee = True
        return {"ok": True, "suite": "entretien classique"}

    def proposer_guilde_ctg(self, tool_input: dict) -> dict:
        accepte = bool(tool_input["accepte"])
        if accepte:
            self.store.update_tiers_lieu(self.tiers_lieu_id, ctg_opt_in=True)
        return {"ok": True, "enregistre": accepte}

    def skip_optional_module(self, tool_input: dict) -> dict:
        module_id = tool_input["module_id"]
        return self._advance_module(module_id)

    def execute(self, tool_name: str, tool_input: dict) -> dict:
        handler = getattr(self, tool_name, None)
        if handler is None:
            return {"error": f"tool inconnu: {tool_name}"}
        return handler(tool_input)
