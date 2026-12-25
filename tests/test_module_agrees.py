"""Things that are written down twice, once in Terraform and once in Python."""

import json
import re
from pathlib import Path

import nat_watch

ROOT = Path(__file__).parent.parent


def test_variables_tf_knows_every_rule():
    block = re.search(r'variable "ignore" \{.*?\n\}\n', (ROOT / "variables.tf").read_text(), re.S).group()
    listed = re.search(r"contains\(\[(.*?)\]", block, re.S).group(1)
    assert set(json.loads(f"[{listed.strip().rstrip(',')}]")) == set(nat_watch.CHECKS)


def test_the_readme_explains_every_rule():
    readme = (ROOT / "README.md").read_text()
    assert [rule for rule in nat_watch.CHECKS if f"`{rule}`" not in readme] == []
