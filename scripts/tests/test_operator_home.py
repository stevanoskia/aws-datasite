"""The operator role (your access to the private servers) is managed only by 00-bootstrap, which is applied by hand.

The CI pipeline applies every other stack. If one of them managed the role, the pipeline could change its address
rule or trust. The role moved out of 10-network with a `removed` block: without `destroy = false`, Terraform would
delete the role instead of forgetting it.
"""

import re
from pathlib import Path

LIVE = Path(__file__).resolve().parents[2] / "terraform" / "live"


def code(path: Path) -> str:
    """The file without comments, so a commented-out line can't pass a test."""
    return re.sub(r"(#|//).*", "", path.read_text(encoding="utf-8"))


def blocks(text: str, keyword: str) -> list[str]:
    """The bodies of all top-level blocks that start with `keyword {` (braces counted, so nested blocks stay inside)."""
    found = []
    for match in re.finditer(rf"^\s*{keyword}\s*\{{", text, re.MULTILINE):
        depth, start = 1, match.end()
        for i in range(start, len(text)):
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            if depth == 0:
                found.append(text[start:i])
                break
    return found


def test_only_the_bootstrap_manages_the_operator_role():
    callers = {
        tf.parent.name
        for tf in LIVE.glob("*/*.tf")
        if re.search(r'source\s*=\s*"\.\./\.\./modules/operator-access"', code(tf))
    }
    assert callers == {"00-bootstrap"}, f"modules/operator-access is called by {sorted(callers)}; only 00-bootstrap may"


def test_the_network_stack_forgets_the_role_without_deleting_it():
    removed = [b for tf in (LIVE / "10-network").glob("*.tf") for b in blocks(code(tf), "removed")]
    operator = [b for b in removed if re.search(r"\bfrom\s*=\s*module\.operator\s*$", b, re.MULTILINE)]
    assert operator, "10-network needs a removed block for module.operator, or Terraform plans to delete the role"
    assert all(re.search(r"lifecycle\s*\{\s*destroy\s*=\s*false\s*\}", b) for b in operator), (
        "the removed block must say destroy = false: otherwise the role is deleted, not just forgotten"
    )
