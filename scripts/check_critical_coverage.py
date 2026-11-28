"""Check line and branch coverage for the modules that score or retain articles."""

import argparse
from pathlib import Path
from xml.etree import ElementTree

# Percentage floors for (lines, branches). These start below the .183 baseline.
FLOORS = {
    "core/processor.py": (90, 80),
    "core/scorer.py": (85, 75),
    "routes/feed_routes.py": (85, 75),
    "services/natural_score_continuations.py": (80, 70),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("coverage_xml", type=Path)
    args = parser.parse_args()
    classes = {node.get("filename"): node for node in
               ElementTree.parse(args.coverage_xml).iterfind(".//class")}
    passed = True
    for filename, (min_lines, min_branches) in FLOORS.items():
        node = classes.get(filename)
        if node is None:
            print(f"{filename} missing from the coverage report")
            passed = False
            continue
        lines = 100 * float(node.attrib["line-rate"])
        branches = 100 * float(node.attrib["branch-rate"])
        print(f"{filename} lines {lines:.2f}% (min {min_lines}%), "
              f"branches {branches:.2f}% (min {min_branches}%)")
        passed &= lines >= min_lines and branches >= min_branches
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
