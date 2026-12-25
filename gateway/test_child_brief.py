import unittest

try:
    from .child_brief import REQUIRED_FIELDS, validate_child_brief
    from .install_development_agents import adaptive_brief
except ImportError:
    from child_brief import REQUIRED_FIELDS, validate_child_brief
    from install_development_agents import adaptive_brief


class ChildBriefValidationTest(unittest.TestCase):
    def setUp(self):
        self.contract = adaptive_brief(
            ["src/main.py", "src/util.py"],
            ["test.py"],
            ["git diff --check"],
        )

    def brief(self, **changes):
        entry = {
            "objective": "Update the main value",
            "paths": ["src/main.py"],
            "decisions": ["Keep the existing helper"],
            "evidence": [],
            "prerequisites": [],
            "expected_result": "Main value updated",
        }
        entry.update(changes)
        return entry

    def test_accepts_compact_briefs_for_the_owning_roles(self):
        self.assertEqual(tuple(self.contract["fields"]), REQUIRED_FIELDS)
        developer = self.brief()
        tester = self.brief(
            paths=["test.py"],
            objective="Add a regression",
            expected_result="Regression covers the updated value",
        )
        validated = validate_child_brief(developer, self.contract, "stack-developer")
        self.assertEqual(validated, developer)
        self.assertEqual(
            validate_child_brief(tester, self.contract, "stack-tester"), tester
        )
        # Validation returns a copy so callers cannot mutate the input lists.
        validated["decisions"].append("extra")
        self.assertEqual(developer["decisions"], ["Keep the existing helper"])
        self.assertEqual(developer["evidence"], [])

    def test_requires_exactly_the_contract_fields(self):
        missing = self.brief()
        del missing["decisions"]
        extra = self.brief(role="stack-developer")
        for bad in (
            missing,
            extra,
            {key: value for key, value in self.brief().items() if key != "paths"},
            [],
            None,
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_child_brief(bad, self.contract, "stack-developer")

    def test_rejects_incomplete_or_malformed_values(self):
        cases = [
            self.brief(objective=""),
            self.brief(objective="   "),
            self.brief(objective=1),
            self.brief(expected_result=""),
            self.brief(expected_result=["done"]),
            self.brief(decisions="not a list"),
            self.brief(decisions=[""]),
            self.brief(decisions=[1]),
            self.brief(evidence="raw log"),
            self.brief(prerequisites=["", "dependency"]),
            self.brief(paths="src/main.py"),
            self.brief(paths=["../outside.py"]),
            self.brief(paths=["src/main.py", "src/Main.py"]),
            self.brief(paths=["src/main.py", "src/main.py"]),
        ]
        for bad in cases:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_child_brief(bad, self.contract, "stack-developer")

    def test_rejects_paths_outside_the_role_assignment(self):
        with self.assertRaises(ValueError) as caught:
            validate_child_brief(
                self.brief(paths=["test.py"]), self.contract, "stack-developer"
            )
        self.assertNotIn("test.py", str(caught.exception))
        with self.assertRaises(ValueError):
            validate_child_brief(
                self.brief(paths=["src/main.py"]), self.contract, "stack-tester"
            )
        with self.assertRaises(ValueError):
            validate_child_brief(
                self.brief(paths=["other.py"]), self.contract, "stack-developer"
            )
        with self.assertRaises(ValueError):
            validate_child_brief(self.brief(), self.contract, "")
        with self.assertRaises(ValueError):
            validate_child_brief(self.brief(), self.contract, None)

    def test_rejects_invalid_contracts(self):
        base = dict(self.contract)
        contracts = [
            None,
            {},
            dict(base, fields=["objective", "paths"]),
            dict(base, fields=["objective", "paths", "decisions", "evidence",
                               "prerequisites", "expected_result", "extra"]),
            dict(base, fields=["objective", "paths", "decisions", "evidence",
                               "prerequisites", "prerequisites"]),
            dict(base, fields=["objective", "paths", "decisions", "evidence",
                               "prerequisites", 1]),
            dict(base, owners=[]),
            dict(base, owners={"src/main.py": ""}),
            dict(base, owners={1: "stack-developer"}),
        ]
        for contract in contracts:
            with self.subTest(contract=contract), self.assertRaises(ValueError):
                validate_child_brief(self.brief(), contract, "stack-developer")


if __name__ == "__main__":
    unittest.main()
