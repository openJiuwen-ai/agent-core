# Presentation Review example

Install the package with the `ppt-review` extra, then install Chromium:

```powershell
uv pip install -e ".[ppt-review]"
python -m playwright install chromium
$env:OPENAI_API_KEY = "your-key"
# For an OpenAI-compatible service, also set OPENAI_BASE_URL.
python examples/rsi/ppt_review/review_example.py D:/runs/deck_001 D:/outputs/review_001
python examples/rsi/ppt_review/review_example.py D:/runs/deck_001 D:/outputs/final_001 --submission
```

Each output directory must be new. Use `--model` to choose a model supported by
your service. Submission requires image input support. The example performs
evaluation only and never accepts versions or edits slides.

See [the Review integration guide](../../../docs/zh/rsi/presentation_review.md)
for input layout, layered checks and report semantics.

To generate a three-page Chinese fixture and run all four entry points with a
real model (including image reviews):

```powershell
python examples/rsi/ppt_review/demo_flow.py .cache/my_review_demo --model YOUR_MODEL
```

The fixture deliberately contains an incorrect latency value and an out-of-bounds
callout. The script evaluates the initial deck, checks predetermined candidate
corrections, and runs turn and submission reviews. Corrections are authored test
fixtures, not model-generated repairs. Each run requires a new output directory;
`flow_summary.json` records the actual outcome of every stage. Use `--prepare-only`
to inspect the HTML/source material before any model calls, then `--run-prepared`
to evaluate it. Real-model evaluations can fail or remain incomplete; the script
does not force successful quality verdicts.

For standalone structured user-requirement evaluation, prepare a JSON request
using the [instruction review guide](../../../docs/zh/rsi/presentation_instruction_review.md), then run:

```powershell
python examples/rsi/ppt_review/instruction_review_example.py D:/reviews/instruction_request.json
```
