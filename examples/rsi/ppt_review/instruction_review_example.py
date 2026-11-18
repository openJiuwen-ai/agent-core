"""Evaluate structured requirements using environment-configured model access."""

import argparse
import json
from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt import check_instructions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request_file", type=Path, help="JSON containing pages, requirements, options and output_dir")
    args = parser.parse_args()
    request = json.loads(args.request_file.read_text(encoding="utf-8"))
    report = check_instructions(request)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
