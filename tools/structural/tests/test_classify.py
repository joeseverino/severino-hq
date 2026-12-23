"""Adversarial examples for conservative structural classifications."""

import json
import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase, tag

from tools.structural import classify as module
from tools.structural.bar import build_inspector

META = """from hq.platform.application.integration_specs import ResourceSpec
from hq.platform.application.search_contracts import SearchDefinition
def resources():
    return (ResourceSpec("example", Capability.READ, handler, search=SearchDefinition("example", Model, "id", ("name",))),)
"""
GO = """package example
func headers(token string) map[string]string {return map[string]string{"Authorization":"Bearer "+token}}
func issue(ctx Context, c Connection) (string,error) { return "",nil }
func scoped(ctx Context, c Connection, scope []string) (string,error) { return "",nil }
func app(ctx Context, c Connection, method string, path string) (Answer,error) {
 token,err := issue(ctx,c)
 if err != nil { return nil,err }
 return http.Request(ctx,path,method,headers(token))
}
func installation(ctx Context, c Connection, method string, path string, scope []string) (Answer,error) {
 jwt,err := scoped(ctx,c,scope)
 if err != nil { return nil,err }
 return http.Request(ctx,path,method,headers(jwt))
}
"""


FP = "0" * 512


def unit(path, name, owner="", fp=FP, lines=range(1, 2)):
    return module.Unit(path, name, owner, tuple(fp[i : i + 8] for i in range(0, 512, 8)), lines)


def slots(agreeing):
    """A fingerprint agreeing with FP on this many of its 64 slots."""

    return "0" * 8 * agreeing + "f" * 8 * (64 - agreeing)


def page(rows, total=None, *, more=False, relation="eq", cols=module.COLUMNS):
    answer = {
        "columns": cols,
        "rows": rows,
        "total": len(rows) if total is None else total,
        "total_relation": relation,
        "has_more": more,
    }
    return {"content": [{"text": json.dumps(answer)}]}


class FingerprintTests(SimpleTestCase):
    def test_a_pair_is_near_from_the_threshold_up_and_only_within_one_language(self):
        near = [unit("a.py", "a"), unit("b.py", "b", fp=slots(55)), unit("c.go", "c")]
        far = [unit("a.py", "a"), unit("b.py", "b", fp=slots(54))]
        self.assertEqual([(a.name, b.name) for a, b in module.near_pairs(near)], [("a", "b")])
        self.assertEqual(list(module.near_pairs(far)), [])

    def test_a_function_never_pairs_with_one_defined_inside_it(self):
        outer, inner = unit("a.py", "outer", lines=range(1, 9)), unit("a.py", "inner", lines=range(2, 8))
        apart = unit("a.py", "apart", lines=range(9, 12))
        self.assertEqual(
            [(a.name, b.name) for a, b in module.near_pairs([outer, inner, apart])],
            [("outer", "apart"), ("inner", "apart")],
        )

    def test_banding_finds_a_pair_whose_differing_slots_spoil_the_most_bands(self):
        """Nine differing slots, as far apart as they fit, at every offset: each
        lands in a band of its own wherever the bands are cut, and the pair is
        still found."""

        for offset in range(7):
            differing = {offset + 7 * step for step in range(9)}
            spread = "".join("f" * 8 if i in differing else "0" * 8 for i in range(64))
            with self.subTest(offset=offset):
                self.assertEqual(len(list(module.near_pairs([unit("a.py", "a"), unit("b.py", "b", fp=spread)]))), 1)

    def test_malformed_partial_or_empty_answers_fail_closed(self):
        row = ["a.py", "alpha", "", FP, "1", "2"]
        self.assertEqual(len(module.fingerprints([page([row], 2, more=True), page([row], 2)])), 2)
        for pages in (
            [page([row[:3]])],
            [page([["a.py", "alpha", "", "xyz", "1", "2"]])],
            [page([["a.py", "alpha", "", FP, "3", "2"]])],
            [page([["a.py", "alpha", "", FP, "", "2"]])],
            [page([row], 2)],
            [page([row], 1, more=True)],
            [page([row], relation="gte")],
            [page([row], cols=module.COLUMNS[:3])],
            [page([row], 2, more=True), page([row], 3)],
            [page([["a.py", "alpha", "", "", "1", "2"]])],
            [page([["", "alpha", "", FP, "1", "2"]])],
            [page([["a.py", "alpha", None, FP, "1", "2"]])],
            [{"isError": True, "content": []}],
            [],
        ):
            with self.assertRaises(ValueError):
                module.fingerprints(pages)


@tag("source")
class DeclarationTests(SimpleTestCase):
    """What counts as a constructor declaration, read from source alone."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def declares(self, text, name="resources"):
        (self.root / "a.py").write_text(text)
        return module.metadata(self.root, "a.py", name)

    def test_only_literals_handed_to_the_contracts_constructors_declare(self):
        """Anything that runs, or could be other than the constructor it reads as, is computed."""

        spec = 'def resources():\n    return (ResourceSpec("example", Capability.READ, handler, {}),)\n'
        head = (
            "from hq.platform.application.integration_specs import CommandAbout, ListRead, ListSort, ResourceSpec\n"
            "from hq.platform.application.search_contracts import SearchDefinition\n"
            "from example.helpers import sorted_by\n"
        )
        for text in (
            META,
            head + spec.format('sorts=ListSort.both("-at", "Newest", "Oldest")'),
            head + spec.format('search=SearchDefinition.of(Model, "id", ("name",))'),
            head + spec.format('sorts=(ListSort("-at", "Newest"),)'),
        ):
            with self.subTest(declares=text):
                self.assertTrue(self.declares(text))
        self.assertFalse(self.declares(META, "other"), "no function of the name")
        for text in (
            META + META.split("\n", 2)[2],
            META + "def ResourceSpec():\n    pass\n",
            META + "class ResourceSpec:\n    pass\n",
            META.replace("def resources", "@cache\ndef resources"),
            META.replace("def resources", "ResourceSpec = execute_business_rule\ndef resources"),
            META.replace("def resources", "if enabled:\n    ResourceSpec = compute\ndef resources"),
            META.replace("def resources", "import example as ResourceSpec\ndef resources"),
            META.replace("resources()", "resources(value)"),
            META.replace("    return (", "    if enabled:\n        return ("),
            META.replace('"example", Capability', "compute(), Capability"),
            META.replace('"example", Capability', '"a" + "b", Capability'),
            META.replace('("name",)))', '("name",), **extra))'),
            META.replace("Capability.READ", "compute().READ"),
            'def resources():\n    return ("example", Capability.READ)\n',
            head + spec.format('sorts=sorted_by("-at")'),
            head + spec.format("rows=Model.objects.filter(kept=True)"),
            head + spec.format('listing=ListRead.ordering("-at")'),
            head + spec.format('about=CommandAbout("Example")'),
        ):
            with self.subTest(computes=text):
                self.assertFalse(self.declares(text))

    def test_a_subclass_adding_only_instance_methods_declares_as_its_base(self):
        """Defined beside the declaration or imported from a module of the
        checkout; anything that could run when it is constructed is computed."""

        head = META.split("def resources", 1)[0]
        sub = "class Found(SearchDefinition):\n    @override\n    def title(self, instance):\n        return ''\n"
        spec = 'def resources():\n    return (ResourceSpec("example", search=Found.of(Model, "id", ())),)\n'
        (self.root / "found.py").write_text(head + sub)
        self.assertTrue(self.declares(head + sub + spec))
        self.assertTrue(self.declares(head + "from .found import Found\n" + spec))
        for added in (
            "    def __post_init__(self):\n        pass\n",
            "    @classmethod\n    def of(cls, *args):\n        return run()\n",
            "    label = compute()\n",
            "Found = other\n",
        ):
            with self.subTest(added=added):
                self.assertFalse(self.declares(head + sub + added + spec))


@tag("source")
class ClassificationTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        built = tempfile.TemporaryDirectory()
        cls.addClassCleanup(built.cleanup)
        cls.inspector = build_inspector(Path(built.name))

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)

    def excused(self, a, b, **files):
        """Why ``a`` and ``b``, each (path, name, owner), are no copy of one another, given ``files``; None when they are one."""

        for name, text in files.items():
            path = self.root / name.replace("__", "/").replace("_go", ".go").replace("_py", ".py")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            subprocess.run(["git", "add", str(path)], cwd=self.root, check=True)
        return module.Classifier(self.root, self.inspector).pair(unit(*a), unit(*b))

    def test_two_go_wrappers_are_excused_only_as_delegations_to_different_producers(self):
        pair = ("a.go", "app"), ("a.go", "installation")
        self.assertIsNotNone(self.excused(*pair, a_go=GO))
        for case, text in {
            "a parameter shadows the decorator": GO.replace(
                "method string, path string", "headers func(string) map[string]string, method string, path string"
            ),
            "a constant is the decorator's argument": GO.replace(
                "package example\n", 'package example\nconst token = "global"\n'
            ),
            "a producer of the same signature": GO.replace(
                "scoped(ctx Context, c Connection, scope []string)", "scoped(ctx Context, c Connection)"
            ).replace("scoped(ctx,c,scope)", "scoped(ctx,c)"),
            "the same producer": GO.replace("scoped(ctx,c,scope)", "issue(ctx,c)"),
            "a call in the argument": GO.replace("headers(token)", "compute(token)").replace(
                "headers(jwt)", "compute(jwt)"
            ),
            "an operation in the argument": GO.replace("headers(token)", "-token").replace("headers(jwt)", "-jwt"),
            "logic in the decorator": GO.replace('"Bearer "+token', "compute(token)"),
        }.items():
            with self.subTest(case):
                self.assertIsNone(self.excused(*pair, a_go=text))

    def test_a_copied_body_is_never_excused_whatever_its_names(self):
        loop = "def compute(values):\n    total = 0\n    for {0} in values:\n        total += {0}\n    return total\n"
        self.assertIsNone(
            self.excused(("a.py", "compute"), ("b.py", "compute"), a_py=loop.format("item"), b_py=loop.format("entry"))
        )
        go = (
            "func {0}(xs []Input) []Output {{ out:=[]Output{{}}; "
            "for _,{1}:=range xs {{out=append(out,Output{{ID:{1}.ID}})}}; return out }}\n"
        )
        text = "package example\n" + go.format("a", "x") + go.format("b", "y")
        self.assertIsNone(self.excused(("a.go", "a"), ("a.go", "b"), a_go=text))

    def test_two_declarations_of_literals_are_excused(self):
        other = META.replace('"example"', '"other"')
        self.assertIsNotNone(self.excused(("a.py", "resources"), ("b.py", "resources"), a_py=META, b_py=other))

    def test_a_generated_file_is_excused_only_with_the_tracked_command_that_writes_it(self):
        pair = ("api/out.go", "a"), ("api/out.go", "b")
        out = "// Code generated by oapi-codegen DO NOT EDIT.\npackage example\nfunc a() {}\nfunc b() {}\n"
        self.assertIsNone(self.excused(*pair, api__out_go=out), "a marker with no provenance")
        command = "package example\n//go:generate stringer -type=Kind\n//go:generate go tool oapi-codegen -config config schema\n"
        source = {"api__out_go": out, "api__generate_go": command, "api__schema": "{}"}
        self.assertIsNotNone(self.excused(*pair, **source, api__config="output: out.go\n"))
        self.assertIsNone(self.excused(*pair, **source, api__config="output: other.go\n"))
        subprocess.run(["git", "rm", "-q", "--cached", "api/schema"], cwd=self.root, check=True)
        with self.assertRaisesRegex(ValueError, "not tracked"):
            self.excused(*pair)
        (self.root / "api/schema").unlink()
        with self.assertRaisesRegex(ValueError, "missing"):
            self.excused(*pair)

    def test_malformed_unreadable_and_outside_source_fail_closed(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.excused(("bad.go", "a"), ("bad.go", "b"), bad_go="not go")
        for path in ("missing.py", "../outside.py"):
            with self.subTest(path), self.assertRaises(ValueError):
                self.excused((path, "a"), (path, "b"))

    def test_two_projections_are_excused_only_over_keys_they_do_not_share(self):
        path = 'def path(p):\n    """A path."""\n    return {"host": p.host, "hops": [h.name for h in p.hops]}\n'
        view = 'class View:\n    def sight(self, s):\n        return {"provider": s.provider, "tally": list(s.tally)}\n'
        self.assertIsNotNone(self.excused(("a.py", "path"), ("b.py", "sight", "View"), a_py=path, b_py=view))
        for body in (
            'return {"host": p.name, "line": p.line}',
            'p.touch()\n    return {"line": p.line}',
            'return {"line": p.line, **p.extra}',
            "return {}",
        ):
            with self.subTest(body):
                other = f"def other(p):\n    {body}\n"
                self.assertIsNone(self.excused(("a.py", "path"), ("b.py", "other"), a_py=path, b_py=other))

    def test_two_bodies_are_excused_as_one_call_of_the_same_function(self):
        text = """package example
func shared[T any](ref string, build func() T) T { return build() }
func other(ref string, build func() int) int { return build() }
func redirects(ref string) int { return shared(ref, func() int { return 1 }) }
func dead(ref string) string { return shared(ref, func() string { return "" }) }
func elsewhere(ref string) int { return other(ref, func() int { return 1 }) }
"""
        self.assertIsNotNone(self.excused(("a.go", "redirects"), ("a.go", "dead"), a_go=text))
        self.assertIsNone(self.excused(("a.go", "redirects"), ("a.go", "elsewhere"), a_go=text))

    def test_two_switch_tables_are_excused_only_over_cases_they_do_not_share(self):
        table = """func %s(err error) *E {
	var e %s
	reason := ""
	switch {
	case errors.As(err, &e):
		reason = "%s"
	case errors.Is(err, %s):
		reason = "refused"
	default:
		reason = fallback(err, "failed")
	}
	return &E{reason: reason}
}
"""
        text = (
            "package example\n"
            + table % ("dial", "*net.DNSError", "no name", "io.EOF")
            + table % ("handshake", "*tls.Error", "untrusted", "io.ErrUnexpectedEOF")
            + table % ("renamed", "*net.DNSError", "other words", "io.ErrClosedPipe")
        )
        self.assertIsNotNone(self.excused(("a.go", "dial"), ("a.go", "handshake"), a_go=text))
        self.assertIsNone(self.excused(("a.go", "dial"), ("a.go", "renamed"), a_go=text))
