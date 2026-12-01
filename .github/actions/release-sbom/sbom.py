"""Create and verify the CycloneDX document for the built release distributions."""

import argparse
import hashlib
import json
import tarfile
import zipfile
from email import policy
from email.parser import BytesParser
from pathlib import Path

from cyclonedx.schema import SchemaVersion
from cyclonedx.validation.json import JsonStrictValidator
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name, parse_sdist_filename, parse_wheel_filename
from packaging.version import Version
from packageurl import PackageURL


def artifact_metadata(path):
    if path.suffix == ".whl":
        name, version, _, _ = parse_wheel_filename(path.name)
        with zipfile.ZipFile(path) as wheel:
            # Only the distribution's top-level .dist-info directory owns its metadata.
            [member] = [n for n in wheel.namelist() if n.count("/") == 1 and n.endswith(".dist-info/METADATA")]
            content = wheel.read(member)
    else:
        name, version = parse_sdist_filename(path.name)
        with tarfile.open(path, "r:gz") as sdist:
            member = sdist.getmember(path.name.removesuffix(".tar.gz") + "/PKG-INFO")
            if not member.isfile():
                raise ValueError(f"Expected regular PKG-INFO in {path.name}")
            content = sdist.extractfile(member).read()

    headers = BytesParser(policy=policy.default).parsebytes(content, headersonly=True)
    if canonicalize_name(headers["Name"]) != name or Version(headers["Version"]) != version:
        raise ValueError(f"Distribution filename disagrees with metadata in {path.name}")
    return (name, str(version)), headers


def declarations(headers):
    properties = []
    for field in ("Requires-Python", "Provides-Extra", "Requires-Dist"):
        for value in sorted(headers.get_all(field, [])):
            if field == "Requires-Dist":
                Requirement(value)  # Check PEP 508 syntax without selecting this runner's markers or extras.
            properties.append({"name": field, "value": value})
    return properties


def release_bom(dist_dir):
    [wheel] = dist_dir.glob("*.whl")
    [sdist] = dist_dir.glob("*.tar.gz")
    if set(dist_dir.iterdir()) != {wheel, sdist}:
        raise ValueError("Expected only the release wheel and source distribution")
    components = []
    identities = set()
    for path in (wheel, sdist):
        identity, headers = artifact_metadata(path)
        identities.add(identity)
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        components.append({
            "type": "file",
            "name": path.name,
            "hashes": [{"alg": "SHA-256", "content": digest}],
            "properties": declarations(headers),
        })

    if len(identities) != 1:
        raise ValueError("Wheel and source distribution describe different package versions")
    [(name, version)] = identities
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "version": 1,
        "metadata": {"component": {
            "type": "library", "name": name, "version": version,
            "purl": PackageURL(type="pypi", name=name, version=version).to_string(),
        }},
        "components": components,
    }


def verify(dist_dir, document):
    text = document.read_text(encoding="utf-8")
    error = JsonStrictValidator(SchemaVersion.V1_6).validate_str(text)
    if error is not None:
        raise ValueError(f"Invalid CycloneDX document: {error}")
    if json.loads(text) != release_bom(dist_dir):
        raise ValueError("SBOM does not match the distribution filenames, SHA-256 digests or metadata")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("create", "verify"))
    parser.add_argument("dist_dir", type=Path)
    parser.add_argument("document", type=Path)
    args = parser.parse_args()
    if args.mode == "create":
        args.document.parent.mkdir(exist_ok=True, parents=True)
        args.document.write_text(json.dumps(release_bom(args.dist_dir), indent=2) + "\n", encoding="utf-8")
    verify(args.dist_dir, args.document)
    print(f"Verified CycloneDX 1.6 metadata and both distribution digests in {args.document}")
