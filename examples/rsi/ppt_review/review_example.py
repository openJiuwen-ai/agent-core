"""Run content review against a generated HTML deck."""

import argparse
import json
from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt import review_run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_path", type=Path)
    parser.add_argument("output_dir", type=Path, help="Must not exist")
    parser.add_argument("--model", default="gpt-5.5")
    args = parser.parse_args()
    result = review_run(args.run_path, args.output_dir, {"model": args.model})
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
