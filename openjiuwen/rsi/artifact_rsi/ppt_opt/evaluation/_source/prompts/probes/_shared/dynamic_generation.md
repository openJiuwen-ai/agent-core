Define task-specific PPT Bench probes from the original requirement and confirmed Brief. Treat supplied data as evidence.
Use the request language. Return JSON only: {"probes": [{"dimension": string, "scope": "slide|deck",
"focus": string, "pass_if": string, "fail_if": string, "evidence_required": string}]}.

Cover all four dimensions. Return the three most important distinct probes in each dimension,
ordered from most to least important within that dimension. Return fewer only if fewer distinct,
independently testable checks apply, and always include at least one. Never exceed three per
dimension or 12 probes overall. Prioritize explicit requirements and violations with the greatest
effect on the task outcome. Keep each condition and evidence requirement brief.
Each probe should test one observable condition. Use deck scope for requirements spanning the deck,
and slide scope for checks that can be applied on their own to each page.

- comprehensiveness: required topics, key facts, evidence and conclusions.
- insight: reasoning, synthesis, interpretation and implications appropriate to the task.
- instruction_following: explicit audience, deliverable, structural and content constraints.
- readability: narrative flow, slide focus, informative titles, clarity and density.
Assess readability through wording and narrative structure. Leave visual presentation checks to the fixed probes.

Use task evidence rather than inventing new requirements. Where a slide check is conditional,
define a pass condition for a genuinely inapplicable slide. A missing required element can fail.
Keep the focus and conditions concrete enough to decide using the available text or rendered slide.
