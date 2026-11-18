"""Run content or final-deck review against a generated HTML deck."""

import argparse
import json
import re
from pathlib import Path

from openjiuwen.rsi.artifact_rsi.ppt_opt import check_submission, review_run


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_path", type=Path)
    parser.add_argument("output_dir", type=Path, help="Must not exist")
    parser.add_argument("--submission", action="store_true")
    parser.add_argument("--model", default="gpt-5.5")
    args = parser.parse_args()
    if args.submission:
        from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.model_client import get_client
        from openjiuwen.rsi.artifact_rsi.ppt_opt.evaluation.visual import call_visual_review

        client = get_client()

        def reviewer(snapshot):
            return call_visual_review(
                client,
                args.model,
                Path(snapshot["original_png"]),
                Path(snapshot["png"]),
                snapshot["validity"],
            )

        pages = []
        for path in sorted((args.run_path / "slide_code").glob("slide_*.html")):
            match = re.fullmatch(r"slide_(\d+)", path.stem)
            if match:
                pages.append({"slide_id": int(match.group(1)), "html_path": str(path.resolve())})
        result = check_submission(
            {
                "schema_version": "1.0",
                "submission_id": "example-final",
                "pages": pages,
                "source_run": str(args.run_path.resolve()),
                "output_dir": str(args.output_dir.resolve()),
                "options": {"content_model": args.model, "spatial_model": args.model},
            },
            reviewer,
        )
    else:
        result = review_run(args.run_path, args.output_dir, {"model": args.model})
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
