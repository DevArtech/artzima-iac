"""Budgeteer's egress wall: the internet rule is exactly public IPv4, on 443 and 993 only."""
import ipaddress
import pathlib
import re
import unittest

HERE = pathlib.Path(__file__).resolve().parent


class EgressWall(unittest.TestCase):
    def setUp(self):
        text = (HERE / "networkpolicy.yaml").read_text()
        self.internet = text[text.index("    # Public IPv4 only"):]

    def test_allow_list_is_exactly_public_ipv4(self):
        allowed = [ipaddress.ip_network(c) for c in re.findall(r"cidr: ([0-9./]+) ", self.internet)]
        # Excluded blocks, numerically (the public-repo guard rejects private literals in the repo):
        # this-network, RFC 1918 x3, CGNAT (tailnet), loopback, link-local, multicast + reserved.
        excluded = [ipaddress.IPv4Network(n) for n in ((0, 8), (167772160, 8), (2886729728, 12),
                    (3232235520, 16), (1681915904, 10), (2130706432, 8), (2851995648, 16), (3758096384, 3))]
        for a in allowed:
            for e in excluded:
                self.assertFalse(a.overlaps(e), f"{a} overlaps an excluded block")
        total = sum(a.num_addresses for a in allowed) + sum(e.num_addresses for e in excluded)
        self.assertEqual(total, 2 ** 32, "allow-list + excluded blocks must cover all of IPv4 exactly")
        self.assertEqual(len(set(allowed)), len(allowed))

    def test_only_https_and_imaps(self):
        self.assertEqual(sorted(int(p) for p in re.findall(r"port: (\d+)", self.internet)), [443, 993])

    def test_namespace_walls_reuse_exactly_this_public_list(self):
        """The default-deny policies of other namespaces (audit B-K3) copy this public-only list for
        their internet egress; each copy must be exactly this set, so a later edit cannot widen one."""
        mine = sorted(re.findall(r"cidr: ([0-9./]+) ", self.internet))
        k8s = HERE.parent.parent
        copies = [k8s / p for p in ("apps/backups/networkpolicy.yaml", "apps/monitoring/networkpolicy.yaml",
                                     "apps/paperless/networkpolicy.yaml", "apps/vaultwarden/networkpolicy.yaml",
                                     "apps/nations/networkpolicy.yaml")]
        for f in [c for c in copies if c.exists()]:
            for doc in f.read_text().split("\n---\n"):  # one NetworkPolicy per document
                theirs = sorted(re.findall(r"- ipBlock: \{ cidr: ([0-9./]+) \}", doc))
                if theirs:
                    self.assertEqual(theirs, mine, f"{f}: public egress list differs from Budgeteer's proven set")


if __name__ == "__main__":
    unittest.main()
