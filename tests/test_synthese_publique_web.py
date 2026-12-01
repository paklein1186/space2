"""Un lieu sans aucune réponse publique obtient une synthèse publique à partir
des notes tirées de pages web publiques — jamais des autres notes (admin,
document déposé), qui peuvent être internes. Sans réseau.

Usage : python3 -m tests.test_synthese_publique_web
"""

import sys
import tempfile
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.agent import enrichissement_public as ep
from src.db.sqlite_store import SqliteStore
from src.db.store import LieuDerive


def check(label, condition):
    print(f"[{'OK ' if condition else 'FAIL'}] {label}")
    assert condition, label


class FauxClient:
    def __init__(self):
        self.prompts = []
        self.messages = self

    def create(self, **kwargs):
        self.prompts.append(kwargs["messages"][0]["content"])
        return types.SimpleNamespace(
            content=[types.SimpleNamespace(type="text", text='{"resume": "Tiers-lieu des métiers d\'art."}')],
            usage=types.SimpleNamespace(input_tokens=1, output_tokens=1))


def main():
    check("sans note web, empreinte inchangée (réponses seules)",
          ep.hash_reponses({"a": 1}) == ep.hash_reponses({"a": 1}, []))
    with tempfile.TemporaryDirectory() as tmp:
        store = SqliteStore(db_path=str(Path(tmp) / "web.sqlite3"))
        lieu = store.get_or_create_tiers_lieu("u1", "Château")
        c = store.get_or_create_contributeur("c1", lieu.id, "autre")
        store.save_lieu_derive(LieuDerive(tiers_lieu_id=lieu.id, donnees={"resume": "interne"},
                                          profil_semantique_texte="", prompt_version="v", model="m",
                                          source_hash="x"))
        store.save_free_text_note(lieu.id, c.id, "note_admin", "SECRET budget interne")
        check("note admin seule : rien de public à présenter", ep.enrichir_public(store, lieu.id) is False)

        store.save_free_text_note(lieu.id, c.id, ep.NOTE_SECTION_WEB_PUBLIC,
                                  "D'après https://exemple.fr : douze artisans d'art occupent le château.")
        client = FauxClient()
        check("note web publique : synthèse calculée", ep.enrichir_public(store, lieu.id, client=client) is True)
        check("la note web est dans le prompt", "douze artisans" in client.prompts[0])
        check("la note admin n'y est pas", "SECRET" not in client.prompts[0])
        check("synthèse enregistrée", store.get_lieu_derive(lieu.id).donnees_publiques["resume"].startswith("Tiers-lieu"))
        check("pas de nouvel appel tant que rien ne change", ep.enrichir_public(store, lieu.id, client=client) is False)


if __name__ == "__main__":
    main()
