"""Small offline contracts for the CI-only compatibility reporter."""

import types
import unittest

import compare_api


ARTIFACT = {"distribution": "route4me", "version": "fixture", "filename": "fixture.whl", "sha256": "fixture"}


def surface(module):
    result = compare_api.collect_modules([module.__name__], importer=lambda name: module)
    return {"schema_version": 1, "artifact": ARTIFACT, **result}


def fixture(**exports):
    module = types.ModuleType("route4me.fixture")
    module.__all__ = list(exports)
    for name, value in exports.items():
        setattr(module, name, value)
    return surface(module)


def changes(old, new):
    return compare_api.compare_callable("route4me.fixture.call", compare_api.signature_record(old),
                                        compare_api.signature_record(new))


class SignatureContracts(unittest.TestCase):
    def test_previously_valid_positional_call_is_reported(self):
        def old(route_id):
            pass

        def new(*, route_id):
            pass

        findings = changes(old, new)
        self.assertTrue(any(item["change"] == "rejected_call" and "1 positional" in item["detail"]
                            for item in findings))

    def test_previously_valid_keyword_call_is_reported(self):
        def old(route_id):
            pass

        def new(route_id, /):
            pass

        findings = changes(old, new)
        self.assertTrue(any(item["change"] == "rejected_call" and "route_id" in item["detail"]
                            for item in findings))

    def test_renamed_public_keyword(self):
        def old(route_id=None, **kwargs):
            pass

        def new(identifier=None, **kwargs):
            pass

        findings = changes(old, new)
        self.assertTrue(any(item["change"] == "public_keyword_removed_or_renamed" for item in findings))
        self.assertTrue(any(item["change"] == "positional_parameter_changed" for item in findings))

    def test_optional_becomes_required(self):
        def old(limit=10):
            pass

        def new(limit):
            pass

        self.assertTrue(any(item["change"] == "optional_became_required" for item in changes(old, new)))

    def test_new_required_keyword_breaks_old_calls(self):
        def old(route_id):
            pass

        def new(route_id, *, account_id):
            pass

        self.assertTrue(any(item["change"] == "rejected_call" for item in changes(old, new)))

    def test_changed_default_is_separate_from_rejected_calls(self):
        def old(limit=10):
            pass

        def new(limit=20):
            pass

        self.assertEqual([item["category"] for item in changes(old, new)], ["default"])

    def test_variadic_positional_narrowing(self):
        def old(*args):
            pass

        def new(first=None, second=None):
            pass

        self.assertTrue(any(item["change"] == "rejected_call" for item in changes(old, new)))

    def test_variadic_keyword_narrowing(self):
        def old(**kwargs):
            pass

        def new(limit=10):
            pass

        self.assertTrue(any(item["change"] == "rejected_call" for item in changes(old, new)))

    def test_new_parameter_can_collide_with_old_kwargs(self):
        def old(*args, **kwargs):
            pass

        def new(limit=10, *args, **kwargs):
            pass

        self.assertTrue(any(item["change"] == "rejected_call" for item in changes(old, new)))

    def test_positional_only_name_remains_available_in_kwargs(self):
        def old(route_id, /, **kwargs):
            pass

        def new(route_id, **kwargs):
            pass

        findings = changes(old, new)
        self.assertTrue(any(item["change"] == "rejected_call" and "route_id" in item["detail"]
                            for item in findings))

    def test_optional_addition_is_compatible(self):
        def old(route_id, *, limit=10):
            pass

        def new(route_id, *, limit=10, offset=0):
            pass

        self.assertEqual(changes(old, new), [])

    def test_reordered_parameters_are_flagged(self):
        def old(first, second):
            pass

        def new(second, first):
            pass

        self.assertTrue(any(item["change"] == "positional_parameter_changed" for item in changes(old, new)))

    def test_opaque_default_requires_review_without_address_noise(self):
        def old(value=object()):
            pass

        def new(value=object()):
            pass

        self.assertEqual([item["change"] for item in changes(old, new)], ["opaque_default"])


class SurfaceContracts(unittest.TestCase):
    def test_removed_alias_is_reported_by_public_name(self):
        class Resource:
            pass

        report = compare_api.compare(fixture(Resource=Resource, HistoricalAlias=Resource), fixture(Resource=Resource))
        self.assertTrue(any(item["symbol"] == "route4me.fixture.HistoricalAlias"
                            and item["change"] == "removed_export" for item in report["findings"]))

    def test_rebound_alias_is_flagged(self):
        class Resource:
            pass

        class Replacement:
            pass

        report = compare_api.compare(fixture(Resource=Resource, Alias=Resource),
                                     fixture(Resource=Resource, Alias=Replacement))
        self.assertTrue(any(item["change"] == "alias_rebound" for item in report["findings"]))

    def test_preserved_alias_and_additive_method_are_compatible(self):
        class OldResource:
            def __init__(self, api=None):
                pass

            def existing(self, route_id):
                pass

        class NewResource(OldResource):
            def added(self, *, limit=10):
                pass

        report = compare_api.compare(fixture(Resource=OldResource, Alias=OldResource),
                                     fixture(Resource=NewResource, Alias=NewResource))
        self.assertEqual(report["findings"], [])

    def test_constructor_and_method_receivers_are_correct(self):
        class Resource:
            def __init__(self, api):
                pass

            def method(self, route_id):
                pass

            @classmethod
            def from_id(cls, route_id):
                pass

            @staticmethod
            def static(route_id):
                pass

        symbols = fixture(Resource=Resource)["symbols"]
        for name in ("method", "from_id", "static"):
            self.assertEqual([parameter["name"] for parameter in
                              symbols[f"route4me.fixture.Resource.{name}"]["parameters"]], ["route_id"])
        self.assertEqual(symbols["route4me.fixture.Resource"]["parameters"][0]["name"], "api")

    def test_failed_candidate_import_is_not_silently_skipped(self):
        class Resource:
            pass

        baseline = fixture(Resource=Resource)

        def missing(name):
            raise ModuleNotFoundError(name)

        candidate = {"schema_version": 1, "artifact": ARTIFACT,
                     **compare_api.collect_modules(baseline["modules"], importer=missing)}
        report = compare_api.compare(baseline, candidate)
        self.assertTrue(report["findings"])
        self.assertTrue(all(item["change"] == "import_failed" for item in report["findings"]))
        self.assertTrue(any(item["symbol"] == "route4me.fixture.Resource" for item in report["findings"]))

    def test_validated_setter_descriptor_is_bound_without_invocation(self):
        class ValidatedField:
            def __get__(self, instance, owner=None):
                if instance is None:
                    return self

                def setter(value):
                    raise AssertionError("Snapshot must never invoke a setter")

                return setter

        ValidatedField.__module__ = "route4me._fields"
        ValidatedField.__qualname__ = "ValidatedField"

        class Resource:
            route_name = ValidatedField()

        member = fixture(Resource=Resource)["symbols"]["route4me.fixture.Resource.route_name"]
        self.assertEqual(member["kind"], "method")
        self.assertEqual([parameter["name"] for parameter in member["parameters"]], ["value"])

    def test_report_includes_artifact_identifiers(self):
        report = compare_api.compare(fixture(), fixture())
        summary = compare_api.markdown(report)
        self.assertIn("fixture.whl", summary)
        self.assertIn("SHA-256 `fixture`", summary)
        self.assertEqual(report["mode"], "reporting")

    def test_snapshot_schema_mismatch_is_an_error(self):
        with self.assertRaises(ValueError):
            compare_api.compare({"schema_version": 2}, {"schema_version": 1})

    def test_recorded_pin_matches_all_artifact_fields(self):
        compare_api.verify_pin(ARTIFACT, {**ARTIFACT, "source": "fixture"})
        for field in ("filename", "distribution", "version", "sha256"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                compare_api.verify_pin(ARTIFACT, {**ARTIFACT, field: "mismatch"})


if __name__ == "__main__":
    unittest.main()
