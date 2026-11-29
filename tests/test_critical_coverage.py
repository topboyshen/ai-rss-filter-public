import sys
from xml.etree import ElementTree

import pytest

from scripts import check_critical_coverage as gate


@pytest.mark.parametrize("defect", [None, "line-rate", "branch-rate", "missing"])
def test_critical_files_must_each_meet_both_floors(tmp_path, monkeypatch, defect):
    classes = ElementTree.Element("classes")
    for name, (lines, branches) in gate.FLOORS.items():
        if name == "core/scorer.py" and defect == "missing":
            continue
        rates = {"line-rate": str(lines / 100), "branch-rate": str(branches / 100)}
        if name == "core/scorer.py" and defect in rates:
            rates[defect] = "0.1"
        ElementTree.SubElement(classes, "class", filename=name, **rates)
    report = tmp_path / "coverage.xml"
    ElementTree.ElementTree(classes).write(report)
    monkeypatch.setattr(sys, "argv", ["coverage-check", str(report)])
    assert gate.main() == int(defect is not None)
