# Presentation Review implementation file manifest

Paths are relative to the repository root. Includes independent instruction evaluation and integrated summaries.

## Source files

```text
openjiuwen/rsi/artifact_rsi/ppt_opt/__init__.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/__init__.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/__init__.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/modules/__init__.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/modules/evaluators/__init__.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/modules/evaluators/eval_tools.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/modules/evaluators/probe_runner.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/modules/source_store/__init__.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/modules/source_store/anchored_doc.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/modules/source_store/models.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/_shared/content_preamble.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/_shared/narrative_preamble.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/_shared/output_schema.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/_shared/visual_preamble.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/A01_thesis_clarity.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/A02_opening_context.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/A03_logical_flow.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/A04_title_content_alignment.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/A05_detail_allocation.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/A06_closing_closure.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/A07_placeholder_slide.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B01_visual_consistency.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B02_layout_inappropriate.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B03_overlap.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B04_text_overflow.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B05_low_contrast.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B06_text_visual_imbalance.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B07_form_misfit.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B08_irrelevant_visual.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B09_density_imbalance.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B10_missing_data_visualization.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B11_text_clarity.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B12_formatting_consistency.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B13_spatial_coherence.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B14_form_redundancy.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B15_container_contract.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B16_text_wall.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B17_raw_figure.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B18_color_semantic_mismatch.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/B20_svg_visual_quality.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/C01_required_sections.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/C02_must_cover_points.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/C03_evidence_included.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/C04_entities_present.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/C05_conclusions_present.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/D01_key_claims_correct.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/D02_numeric_accuracy.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/D03_entity_accuracy.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/D04_chart_interpretation.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/D05_causality_check.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/D06_spelling_terminology.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/E01_traceability.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/E02_no_fabrication.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/E03_faithful_compression.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/E04_non_misleading_omission.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/probes/probe_registry.json
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/shared/global_judgment_rules.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/shared/json_output_rules.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/prompts/shared/uncertainty_policy.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/schemas/__init__.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/schemas/blueprint.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/schemas/common.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/schemas/evidence.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/schemas/experiment_config.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/schemas/extraction.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/schemas/issue.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/schemas/issue_types.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/utils/__init__.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/utils/image_ops.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/utils/io_utils.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/utils/issue_identity.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/_source/utils/json_utils.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/checks.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/constraints.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/contracts.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/coordinator.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/editorial.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/guards.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/instruction/__init__.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/instruction/checks.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/instruction/evaluator.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/instruction/evidence.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/instruction/prompts/instruction_judge.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/instruction/reporting.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/model_client.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/models.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/paths.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/probes.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/reading.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/regression.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/reporting.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/runtime.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/schema/__init__.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/schema/instruction.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/snapshot.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/source_context.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/spatial.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/third_party/README.md
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/third_party/ReDeck_LICENSE.txt
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/typography.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/visual.py
openjiuwen/rsi/artifact_rsi/ppt_opt/evaluation/worker.py
```

## Tests, examples and integration guides

```text
tests/unit_tests/rsi/artifact_rsi/ppt_opt/evaluation/test_contracts.py
tests/unit_tests/rsi/artifact_rsi/ppt_opt/evaluation/test_guards.py
tests/unit_tests/rsi/artifact_rsi/ppt_opt/evaluation/test_instruction_contracts.py
tests/unit_tests/rsi/artifact_rsi/ppt_opt/evaluation/test_instruction_reporting.py
tests/system_tests/rsi/artifact_rsi/ppt_opt/evaluation/conftest.py
tests/system_tests/rsi/artifact_rsi/ppt_opt/evaluation/test_instruction_evaluation.py
tests/system_tests/rsi/artifact_rsi/ppt_opt/evaluation/test_review_pipeline.py
tests/system_tests/rsi/artifact_rsi/ppt_opt/evaluation/test_snapshot.py
examples/rsi/ppt_review/demo_flow.py
examples/rsi/ppt_review/instruction_review_example.py
examples/rsi/ppt_review/README.md
examples/rsi/ppt_review/review_example.py
docs/zh/rsi/presentation_review.md
docs/zh/rsi/presentation_instruction_review.md
```

Modified existing configuration: `pyproject.toml` (optional dependencies and package resources).
`openjiuwen/rsi/artifact_rsi/__init__.py` uses lazy provider exports.

Native ReDeck evidence models and prompts retain their private `_source/` layout.
Instruction requirements and decisions are in `evaluation/schema/instruction.py`;
the independent judge, machine rules and reporting are in `evaluation/instruction/`.
