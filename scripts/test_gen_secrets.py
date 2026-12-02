#!/usr/bin/env python3
"""make gen-secrets recipes: the Gameroom owner hash (scrypt) and plain copies.
Offline; fictional values only (make lint)."""
from __future__ import annotations

import base64
import hashlib
import pathlib
import re
import sys
import unicodedata
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import gen_secrets  # noqa: E402
import secrets_check  # noqa: E402

# The published test vector of the-gameroom docs/accounts.md "Hash format" (also in its
# packages/auth/src/auth.test.ts). The password is made up for the vector only.
VECTOR_PASSWORD = "Gameroom test vector: café au lait 42"
VECTOR_SALT = bytes(range(16))
VECTOR_HASH = "scrypt:ln=16,r=8,p=2:AAECAwQFBgcICQoLDA0ODw:qCVv3eUbs15aY2qr2knGx--163tJHYulE9eJWlJWyX8"
FORMAT = re.compile(r"^scrypt:ln=16,r=8,p=2:[A-Za-z0-9_-]{22}:[A-Za-z0-9_-]{43}$")


def b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class GameroomScrypt(unittest.TestCase):
    def test_vector(self):
        self.assertEqual(gen_secrets.gameroom_scrypt(VECTOR_PASSWORD, VECTOR_SALT), VECTOR_HASH)

    def test_nfc(self):
        # "e" + combining acute (NFD) must hash like the precomposed U+00E9.
        nfd = unicodedata.normalize("NFD", VECTOR_PASSWORD)
        self.assertNotEqual(nfd, VECTOR_PASSWORD)
        self.assertEqual(gen_secrets.gameroom_scrypt(nfd, VECTOR_SALT), VECTOR_HASH)

    def test_random_salt_format_and_verifies(self):
        a = gen_secrets.gameroom_scrypt("fictional-value-one")
        b = gen_secrets.gameroom_scrypt("fictional-value-one")
        for h in (a, b):
            self.assertRegex(h, FORMAT)
            self.assertNotIn("$", h)  # no shell/.env escaping needed (accounts.md)
        self.assertNotEqual(a, b)  # fresh salt per hash
        _, _, salt, key = a.split(":")
        self.assertEqual(len(b64d(salt)), 16)
        again = hashlib.scrypt(b"fictional-value-one", salt=b64d(salt), n=2**16, r=8, p=2, dklen=32,
                               maxmem=256 * 1024 * 1024)
        self.assertEqual(b64d(key), again)

    def test_generate_spec(self):
        seen = []

        def read_source(path):
            seen.append(path)
            return VECTOR_PASSWORD

        h = gen_secrets.generate("gameroom-scrypt-of:/operator/GAMEROOM_OWNER_PASSWORD", read_source)
        self.assertEqual(seen, ["/operator/GAMEROOM_OWNER_PASSWORD"])
        self.assertRegex(h, FORMAT)
        salt = b64d(h.split(":")[2])
        self.assertEqual(gen_secrets.gameroom_scrypt(VECTOR_PASSWORD, salt), h)


# Shared with DevArtech/budgeteer src/lib/server/seed.test.ts (VECTOR_PASSWORD / VECTOR_HASH): the app
# verifies this exact string against this password. The password is made up for the vector only.
BG_VECTOR_PASSWORD = "Budgeteer test vector: caf\u00e9 au lait 42"
BG_VECTOR_SALT = bytes(range(16))
BG_VECTOR_HASH = "scrypt$16384$AAECAwQFBgcICQoLDA0ODw$7ppe7OuFsYyVThSslELY09lGc8nbs2_fsWCBt0LwShw"
BG_FORMAT = re.compile(r"^scrypt\$16384\$[A-Za-z0-9_-]{22}\$[A-Za-z0-9_-]{43}$")  # the app's isPasswordHash


class BudgeteerScrypt(unittest.TestCase):
    def test_vector(self):
        self.assertEqual(gen_secrets.budgeteer_scrypt(BG_VECTOR_PASSWORD, BG_VECTOR_SALT), BG_VECTOR_HASH)

    def test_random_salt_format_and_verifies(self):
        a = gen_secrets.budgeteer_scrypt("fictional-value-one")
        b = gen_secrets.budgeteer_scrypt("fictional-value-one")
        for h in (a, b):
            self.assertRegex(h, BG_FORMAT)
        self.assertNotEqual(a, b)  # fresh salt per hash
        _, _, salt, key = a.split("$")
        self.assertEqual(len(b64d(salt)), 16)
        again = hashlib.scrypt(b"fictional-value-one", salt=b64d(salt), n=2**14, r=8, p=1, dklen=32)
        self.assertEqual(b64d(key), again)

    def test_generate_spec(self):
        seen = []

        def read_source(path):
            seen.append(path)
            return BG_VECTOR_PASSWORD

        h = gen_secrets.generate("budgeteer-scrypt-of:/operator/BUDGETEER_ADMIN_PASSWORD", read_source)
        self.assertEqual(seen, ["/operator/BUDGETEER_ADMIN_PASSWORD"])
        self.assertRegex(h, BG_FORMAT)
        self.assertEqual(gen_secrets.budgeteer_scrypt(BG_VECTOR_PASSWORD, b64d(h.split("$")[2])), h)


class CopyOf(unittest.TestCase):
    def test_copy(self):
        self.assertEqual(gen_secrets.generate("copy-of:/operator/X", {"/operator/X": "fictional-value-u"}.get),
                         "fictional-value-u")


class ManifestSpecs(unittest.TestCase):
    def test_specs_accepted(self):
        m = {"/operator": {"P": {"by": "operator"}, "U": {"by": "operator"}},
             "/k8s/gameroom": {"H": {"by": "generated", "generate": "gameroom-scrypt-of:/operator/P"},
                               "C": {"by": "generated", "generate": "copy-of:/operator/U"}}}
        self.assertEqual(secrets_check.check_specs(m), [])

    def test_unknown_source_refused(self):
        m = {"/k8s/gameroom": {"H": {"by": "generated", "generate": "gameroom-scrypt-of:/operator/NOPE"}}}
        self.assertTrue(secrets_check.check_specs(m))

    def test_repo_manifest_uses_them(self):
        _, secrets = secrets_check.load_manifest()
        g = secrets["/k8s/gameroom"]
        self.assertEqual(g["OWNER_PASSWORD_HASH"]["generate"], "gameroom-scrypt-of:/operator/GAMEROOM_OWNER_PASSWORD")
        self.assertEqual(g["OWNER_USERNAME"]["generate"], "copy-of:/operator/GAMEROOM_OWNER_USERNAME")


if __name__ == "__main__":
    unittest.main()
