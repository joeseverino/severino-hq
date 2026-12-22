"""The import contract that holds how many modules the image runs import one another in a cycle.

import-linter's own contracts refuse any cycle (``acyclic_siblings``) or
except one import at a time (``ignored_imports``), and the graph HQ starts from
needs hundreds of exceptions to pass. So this contract, registered through
import-linter's ``contract_types``, counts the modules in a cycle and holds
the count to the one ``pyproject.toml`` declares, as ESLint's suppressions and
import-linter's unmatched ignores hold theirs: a change that adds a module
fails, and one that frees a module lowers the declared count with it.
``audit:cycle`` prints the same cycles and the imports that break them.
"""

from collections.abc import Iterable, Mapping
from typing import Any, override

import grimp
from importlinter.application import contract_utils, output
from importlinter.domain import fields
from importlinter.domain.contract import Contract, ContractCheck


def served(graph: grimp.ImportGraph, packages: Iterable[str]) -> dict[str, list[str]]:
    """Each module of the packages the image runs, less tests and migrations, and the ones of them it imports."""

    modules = {
        module
        for package in packages
        for module in graph.find_matching_modules(f"{package}.**") | {package}
        if ".tests." not in f"{module}." and ".migrations." not in f"{module}."
    }
    return {
        m: sorted(d for d in graph.find_modules_directly_imported_by(m) if d in modules and d != m) for m in modules
    }


def cycles(imports: Mapping[str, list[str]]) -> list[list[str]]:
    """Tarjan's strongly connected components of more than one module, largest first."""

    order: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    held: set[str] = set()
    found: list[list[str]] = []
    for root in sorted(imports):
        if root in order:
            continue
        walk = [(root, iter(imports[root]))]
        order[root] = low[root] = len(order)
        stack.append(root)
        held.add(root)
        while walk:
            node, ahead = walk[-1]
            step = next(ahead, None)
            if step is None:
                walk.pop()
                if walk:
                    low[walk[-1][0]] = min(low[walk[-1][0]], low[node])
                if low[node] == order[node]:
                    group = []
                    while True:
                        each = stack.pop()
                        held.discard(each)
                        group.append(each)
                        if each == node:
                            break
                    if len(group) > 1:
                        found.append(sorted(group))
            elif step not in order:
                order[step] = low[step] = len(order)
                stack.append(step)
                held.add(step)
                walk.append((step, iter(imports[step])))
            elif step in held:
                low[node] = min(low[node], order[step])
    return sorted(found, key=len, reverse=True)


class ModulesInCycles(Contract):
    packages = fields.ListField(subfield=fields.StringField())
    modules = fields.IntegerField(minimum=0)
    broken_contract_guidance = fields.TextField(required=False)

    @override
    def check(self, graph: grimp.ImportGraph, verbose: bool, **kwargs: Any) -> ContractCheck:
        # import-linter types a field as its declaration, not as the value it reads.
        groups = cycles(served(graph, self.packages))  # type: ignore[arg-type]
        found = sum(map(len, groups))
        return ContractCheck(kept=found == self.modules, metadata={"found": found})  # type: ignore[comparison-overlap]

    @override
    def render_broken_contract(self, check: ContractCheck) -> None:
        found, declared = check.metadata["found"], self.modules
        if found > declared:
            output.print_error(f"{found} modules import one another in a cycle, past the {declared} declared.")
            contract_utils.render_broken_contract_guidance(self.broken_contract_guidance)  # type: ignore[arg-type]  # as above
        else:
            output.print_error(
                f"{found} modules import one another in a cycle: lower `modules` from {declared} to {found}."
            )
