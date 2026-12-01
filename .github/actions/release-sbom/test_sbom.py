"""Offline regressions for the release assets built by this CI job."""

import json
import shutil
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path

from sbom import declarations, verify


class ReleaseSbomTest(unittest.TestCase):
    def test_preserves_inactive_markers_and_both_kinds_of_extras(self):
        headers = EmailMessage()
        headers["Provides-Extra"] = "doc"
        spec = 'some-package[syntax]>=2,!=3; (python_version < "3.10" or sys_platform == "win32") and extra == "doc"'
        headers["Requires-Dist"] = spec
        self.assertEqual(declarations(headers), [
            {"name": "Provides-Extra", "value": "doc"},
            {"name": "Requires-Dist", "value": spec},
        ])

    def test_rejects_changed_artifact_and_invalid_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp) / "dist"
            shutil.copytree("dist", dist)
            document = Path(tmp) / "route4me.cdx.json"
            shutil.copyfile("release-assets/route4me.cdx.json", document)
            verify(dist, document)
            with next(dist.glob("*.whl")).open("ab") as wheel:
                wheel.write(b"changed artifact")
            with self.assertRaisesRegex(ValueError, "does not match"):
                verify(dist, document)
            invalid = json.loads(document.read_text(encoding="utf-8"))
            invalid["unexpected-field"] = True
            document.write_text(json.dumps(invalid), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Invalid CycloneDX"):
                verify(dist, document)
