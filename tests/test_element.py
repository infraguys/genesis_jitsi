import os
import pathlib
import subprocess
import tempfile
import unittest

import jinja2
import yaml


REPOSITORY = pathlib.Path(os.environ.get("MEET_TEST_TREE", pathlib.Path(__file__).resolve().parents[1]))
ELEMENT = REPOSITORY / ("exordos" if (REPOSITORY / "exordos").is_dir() else "genesis")
CONFIGURE = ELEMENT / "images" / "configure.sh"
IMAGE_REFERENCE = "urn:images:2d45cfc3-1dff-4f4b-9a9e-04aa6ae7d749"
HOST = "meet.example.test"


def run_configure_function(function, *args):
    return subprocess.run(
        ["bash", "-c", 'source "$1"; shift; "$@"', "meet-test", str(CONFIGURE), function, *map(str, args)],
        capture_output=True,
        text=True,
    )


class ManifestTest(unittest.TestCase):
    def setUp(self):
        manifest_path = ELEMENT / "manifests" / "jitsi.yaml.j2"
        self.template = jinja2.Environment(undefined=jinja2.StrictUndefined).from_string(
            manifest_path.read_text()
        )
        self.manifest = self.render_manifest()
        self.resources = self.manifest["resources"]

    def render_manifest(self, **values):
        return yaml.safe_load(
            self.template.render(
                version="0.0.1",
                public_domain="example.test",
                images={"genesis_jitsi": IMAGE_REFERENCE},
                **values,
            )
        )

    def test_meet_has_a_dedicated_project_by_default_and_accepts_an_override(self):
        projects = {
            item["project_id"]
            for group in self.resources.values()
            for item in group.values()
            if "project_id" in item
        }
        self.assertEqual(projects, {"$core.iam.projects.$jitsi_project:uuid"})
        self.assertEqual(self.resources["$core.iam.projects"]["jitsi_project"]["name"], "meet-jitsi")

        project = "dc4b92f8-7180-460e-9dc8-42eb18e0be4c"
        configured = self.render_manifest(project_id=project)
        self.assertNotIn("$core.iam.projects", configured["resources"])
        self.assertTrue(
            all(
                item["project_id"] == project
                for group in configured["resources"].values()
                for item in group.values()
            )
        )

    def test_build_packages_the_image_referenced_by_the_manifest(self):
        build = yaml.safe_load((ELEMENT / "exordos.yaml").read_text())["build"]
        self.assertEqual(build["elements"][0]["manifest"], "manifests/jitsi.yaml.j2")
        self.assertEqual(build["elements"][0]["images"][0]["name"], "genesis-jitsi")
        self.assertEqual(
            self.resources["$core.compute.nodes"]["genesis_jitsi"]["disk_spec"]["disks"][0]["image"],
            IMAGE_REFERENCE,
        )

    def test_certificate_renewal_targets_load_balancer_and_guest(self):
        certificate = self.resources["$core.secret.certificates"]["jitsi_cert"]
        self.assertIsInstance(certificate["domains"], list)
        self.assertEqual(certificate["method"]["kind"], "dns_core")
        self.assertEqual(certificate["domains"], [HOST, f"*.{HOST}"])
        vhost = self.resources["$core.network.lb.$jitsi_lb.vhosts"]["jitsi_https"]
        configuration = self.resources["$core.config.configs"]["genesis_jitsi_config"]
        self.assertEqual(configuration["mode"], "0600")
        self.assertEqual(configuration["owner"], "root")
        self.assertEqual(configuration["target"]["node"], "$core.compute.nodes.$genesis_jitsi:uuid")
        for field in ("crt", "key"):
            self.assertIn(vhost["cert"][field], configuration["body"]["content"])
        self.assertEqual(
            configuration["on_change"]["command"],
            "/usr/bin/systemctl start exordos-jitsi-configure.service",
        )

    def test_dns_uses_an_explicit_zone_or_exports_the_ingress(self):
        imports = self.manifest.get("imports", {})
        self.assertNotIn("$core.dns.domains.$public_domain", [item["link"] for item in imports.values()])
        self.assertEqual(self.manifest["exports"]["ingress"]["link"], "$core.network.lb.$jitsi_lb")

        domain = "$core.dns.domains.$local_domain"
        manifest = self.render_manifest(dns_zone=domain)
        self.assertEqual(manifest["imports"]["meet_dns_zone"]["link"], domain)
        record = manifest["resources"]["$jitsi.imports.$meet_dns_zone.records"]["jitsi_a_record"]
        self.assertEqual(record["domain"], "$jitsi.imports.$meet_dns_zone:uuid")
        self.assertEqual(record["record"]["name"], "meet")

    def test_turn_tls_uses_the_coturn_listener(self):
        listener = self.resources["$core.network.lb.$jitsi_lb.vhosts"]["jitsi_tcp_5349"]
        self.assertEqual((listener["protocol"], listener["port"]), ("tcp", 5349))
        route = self.resources["$core.network.lb.$jitsi_lb.vhosts.$jitsi_tcp_5349.routes"][
            "jitsi_tcp_5349_route"
        ]
        self.assertEqual(route["condition"], {"kind": "raw"})
        pool_name = route["actions"][0]["pool"].rsplit(".$", 1)[1].split(":", 1)[0]
        pool = self.resources["$core.network.lb.$jitsi_lb.backend_pools"][pool_name]
        self.assertEqual(pool["endpoints"][0]["port"], 5349)


class GuestConfigurationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = pathlib.Path(temporary.name)

    def test_meet_configuration_can_be_reapplied_and_branding_disabled(self):
        original = self.directory / "original.js"
        temporary = self.directory / "first.js"
        applied = self.directory / "applied.js"
        original.write_text("config.custom = 'keep';\nconfig.host = '___JITSI_FQDN___';\n")

        first = run_configure_function("write_meet_config", original, HOST, "true", temporary)
        self.assertEqual(first.returncode, 0, first.stderr)
        repeat = run_configure_function("write_meet_config", temporary, HOST, "true", applied)
        self.assertEqual(repeat.returncode, 0, repeat.stderr)
        self.assertEqual(applied.read_bytes(), temporary.read_bytes())

        changed = run_configure_function("write_meet_config", temporary, HOST, "false", applied)
        self.assertEqual(changed.returncode, 0, changed.stderr)
        result = applied.read_text()
        self.assertEqual(result.count("config.whiteboard"), 1)
        self.assertNotIn("dynamicBrandingUrl", result)
        self.assertIn("config.custom = 'keep';", result)
        self.assertIn(f"config.host = '{HOST}';", result)

    def make_certificate(self, stem):
        certificate = self.directory / f"{stem}.crt"
        private_key = self.directory / f"{stem}.key"
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "ec",
                "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "1",
                "-subj", f"/CN={HOST}", "-addext", f"subjectAltName=DNS:{HOST}",
                "-keyout", str(private_key), "-out", str(certificate),
            ],
            check=True,
            capture_output=True,
        )
        return certificate, private_key

    def test_certificate_pair_is_validated_before_installation(self):
        certificate, private_key = self.make_certificate("renewal")
        _, wrong_key = self.make_certificate("different")
        deployment = self.directory / "deployment.conf"
        chain = self.directory / "chain"
        key = self.directory / "key"

        deployment.write_bytes(b"JITSI_BRANDING=false\n" + certificate.read_bytes() + private_key.read_bytes())
        accepted = run_configure_function("extract_certificate", deployment, HOST, chain, key)
        self.assertEqual(accepted.returncode, 0, accepted.stderr)
        self.assertEqual(chain.read_bytes(), certificate.read_bytes())
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        wrong_name = run_configure_function("extract_certificate", deployment, "else.example.test", chain, key)
        self.assertNotEqual(wrong_name.returncode, 0)

        deployment.write_bytes(certificate.read_bytes() + wrong_key.read_bytes())
        mismatched = run_configure_function("extract_certificate", deployment, HOST, chain, key)
        self.assertNotEqual(mismatched.returncode, 0)


if __name__ == "__main__":
    unittest.main()
