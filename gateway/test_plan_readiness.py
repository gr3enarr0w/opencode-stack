import unittest
try:
    from gateway.plan_readiness import ready_assignments as ready
except ModuleNotFoundError:
    from plan_readiness import ready_assignments as ready

APPROVED = {"a.py", "b.py", "c.py", "sub/D.py", "sub/d.py"}

def item(ident, reads=(), writes=(), depends=()):
    return {"id": ident, "reads": list(reads), "writes": list(writes), "depends_on": list(depends)}

class ReadinessTests(unittest.TestCase):
    def test_independent_readers_and_ordered_writer_serialization(self):
        plan = [item("w1", writes=["a.py"]), item("w2", writes=["a.py"]),
                item("r1", reads=["b.py"]), item("r2", reads=["b.py"]),
                item("r3", reads=["a.py"]), item("late", reads=["c.py"])]
        self.assertEqual(ready(plan, APPROVED), ("w1", "r1", "r2", "late"))
    def test_two_producers_and_dependent_not_ready_from_selection(self):
        plan = [item("p1", writes=["a.py"]), item("p2", writes=["b.py"]),
                item("check", reads=["c.py"], depends=["p1", "p2"])]
        self.assertEqual(ready(plan, APPROVED), ("p1", "p2"))
        self.assertEqual(ready(plan, APPROVED, accepted=("p1",)), ("p2",))
        self.assertEqual(ready(plan, APPROVED, accepted={"p1", "p2"}), ("check",))
        self.assertEqual(ready(plan, APPROVED, accepted={"p1"}, running={"p2"}), ())
    def test_running_conflicts_and_case_aliases(self):
        plan = [item("run", reads=["a.py"], writes=["sub/D.py"]),
                item("w", writes=["sub/d.py"]), item("r", reads=["sub/d.py"]),
                item("rw", writes=["a.py"]), item("free", writes=["b.py"])]
        self.assertEqual(ready(plan, APPROVED, running={"run"}), ("free",))
        aliases = [item("first", writes=["sub/D.py"]), item("second", writes=["sub/d.py"]),
                   item("reader", reads=["sub/d.py"]), item("other", reads=["c.py"])]
        self.assertEqual(ready(aliases, APPROVED), ("first", "other"))
        with self.assertRaises(ValueError):
            ready(plan, APPROVED, running={"run", "w"})
    def test_external_accepted_dependency_and_state_consistency(self):
        plan = [item("dep", depends=["external"])]
        with self.assertRaises(ValueError):
            ready(plan, APPROVED)
        self.assertEqual(ready(plan, APPROVED, accepted={"external"}), ("dep",))
        waiting = [item("base"), item("child", depends=["base"])]
        self.assertEqual(ready(waiting, APPROVED), ("base",))
        self.assertEqual(ready(waiting, APPROVED, accepted={"base"}), ("child",))
        for accepted, running in [({"external"}, {"external"}), ((), {"missing"}), ((), {"dep"}), ({"dep"}, ())]:
            with self.subTest(accepted=accepted, running=running), self.assertRaises(ValueError):
                ready(plan, APPROVED, accepted=accepted, running=running)
    def test_rejects_malformed_plans_and_cycles(self):
        good = item("ok", reads=["a.py"])
        bad_plans = [
            ("not-a-list", ("x",)), ("entry", [good, "bad"]),
            ("missing", [good, {"id": "x", "reads": [], "writes": []}]),
            ("extra", [good, dict(good, extra=1)]), ("id", [item("")]), ("id-type", [item(3)]),
            ("duplicate", [good, good]), ("tuple-resources", [{"id": "x", "reads": ("a.py",), "writes": [], "depends_on": []}]),
            ("bad-element", [good, item("x", reads=[1])]), ("bad-deps", [item("x", depends="ok")]),
            ("bad-dep-element", [good, item("x", depends=[""])]), ("unknown-dep", [item("x", depends=["nobody"])]),
            ("self-cycle", [item("x", depends=["x"])]),
            ("cycle", [item("x", depends=["y"]), item("y", depends=["x"])]),
        ]
        for name, plan in bad_plans:
            with self.subTest(name), self.assertRaises(ValueError):
                ready(plan, APPROVED)
    def test_path_scope_canonical_and_no_leakage(self):
        bad_paths = ["", "/private/secret.py", "sub/../secret.py", "./secret.py", "sub//secret.py",
                     "sub\\secret.py", "sub/", "C:/secret.py", "x\x00.py"]
        for path in bad_paths:
            for approved in (APPROVED, {path}):
                with self.subTest(path=path, approved=approved), self.assertRaises(ValueError) as caught:
                    ready([item("x", reads=[path])], approved)
                message = str(caught.exception)
                self.assertFalse("secret" in message or (path and path in message))
        with self.assertRaises(ValueError) as caught:
            ready([item("x", writes=["private/secret.py"])], APPROVED)
        self.assertNotIn("secret", str(caught.exception))
        with self.assertRaises(ValueError):
            ready([item("x", reads=["SUB/D.py"])], {"sub/D.py"})
    def test_rejects_bad_ids_and_approved_types(self):
        plan = [item("ok")]
        for approved in ("a.py", ["a.py"], None):
            with self.subTest(approved=approved), self.assertRaises(ValueError):
                ready(plan, approved)
        for bad_plan in (("x",), "x", None):
            with self.assertRaises(ValueError):
                ready(bad_plan, APPROVED)
        bad_states = [("accepted-str", "ok", ()), ("accepted-duplicate", ["ok", "ok"], ()), ("accepted-element", [1], ()),
                      ("running-str", (), "ok"), ("running-duplicate", (), ["ok", "ok"]), ("overlap", {"ok"}, {"ok"})]
        for name, accepted, running in bad_states:
            with self.subTest(name), self.assertRaises(ValueError):
                ready(plan, APPROVED, accepted=accepted, running=running)

if __name__ == "__main__":
    unittest.main()
