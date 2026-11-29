from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from edgebundle.content import describe_tree
from edgebundle.demo import BASE, CANDIDATE, delta, files
from edgebundle.service import Service
from edgebundle.store import connect, snapshot


class Bench(TestCase):
    durable = False

    def setUp(self):
        if self.durable:
            tmp = self.enterContext(TemporaryDirectory())
            self.path = Path(tmp) / "bench.sqlite"
        else:
            self.path = ":memory:"
        self.db = self.enterContext(closing(connect(self.path)))
        self.service = Service(self.db)
        self.count = 0

    def run_command(self, action, expected, **data):
        self.count += 1
        outcome = self.service.command(action, f"case-{self.count:03}", data)
        self.assertEqual(expected, outcome["code"], outcome)
        return outcome

    def rows(self, table):
        return snapshot(self.db, table)

    def release(self, name, content, platform="arm64"):
        return self.run_command("declare-release", "release_declared", release=name,
                                manifest=describe_tree(content), platform=platform)

    def full(self, release, data, cartridge, image, uses=None):
        request = dict(cartridge=cartridge, target=release, format="full", entries=files(data))
        if uses is not None:
            request["uses"] = uses
        self.run_command("record-cartridge", "cartridge_recorded", **request)
        return self.run_command("materialize", "image_materialized", image=image, cartridge=cartridge)

    def delta(self, release, base, changes, cartridge, image, base_image, expected="image_materialized", uses=None):
        request = dict(cartridge=cartridge, target=release, base=base, format="delta", entries=changes)
        if uses is not None:
            request["uses"] = uses
        self.run_command("record-cartridge", "cartridge_recorded", **request)
        return self.run_command("materialize", expected, image=image, cartridge=cartridge,
                                base_image=base_image)

    def catalog(self):
        self.release("v1", BASE)
        self.release("v2", CANDIDATE)
        self.full("v1", BASE, "v1-key", "base")
        self.delta("v2", "v1", delta(BASE, CANDIDATE), "v2-key", "delta", "base")
        self.full("v2", CANDIDATE, "v2-full", "replacement")

    def observe(self, revision, gen, contents, expected="inventory_current", site="ridge"):
        return self.run_command("observe-site", expected, site=site, generation=gen,
                                revision=revision, previous=revision - 1 or None, observed=describe_tree(contents))

    def register(self, quota=100, site="ridge", platform="arm64"):
        self.run_command("register-site", "site_registered", site=site, platform=platform, quota=quota)
        self.observe(1, 0, {}, site=site)

    def start(self, stage, image, expected="stage_opened", site="ridge"):
        return self.run_command("start-stage", expected, stage=stage, site=site, image=image)

    def copy(self, stage, content, expected="stage_copied"):
        return self.run_command("copy-files", expected, stage=stage, files=files(content))

    def verify(self, stage, expected="stage_verified"):
        return self.run_command("verify-stage", expected, stage=stage)

    def activate(self, stage, expected="release_activated"):
        return self.run_command("activate", expected, stage=stage)

    def install(self, stage, image, content, site="ridge"):
        self.start(stage, image, site=site)
        self.copy(stage, content)
        self.verify(stage)
        return self.activate(stage)

    def installed_base(self, quota=100):
        self.catalog()
        self.register(quota=quota)
        self.install("deploy-1", "base", BASE)
        self.observe(2, 1, BASE)

    def grant(self, route, issuer, name, generation=2, expected="recovery_authorized"):
        return self.run_command("authorize-recovery", expected, grant=name, site="ridge", generation=generation,
                                operator="tech", route=route, issuer=issuer)
