---
name: web
description: Evaluate websites and interactive web applications from static artifacts and user-visible supporting evidence.
kind: judge-skill
artifact_markers_any: index.html,index.htm
task_markers_any: website,web page,web app,browser,HTML,网页,网站,浏览器
---

# Web Judge Skill

Evaluate the delivered website from its HTML, CSS, JavaScript, and other supplied
artifacts. Local browser execution is not available, so do not claim to have
observed live page behavior, console output, viewport measurements, or runtime
interaction state.

## Evidence priority

1. Use full-file deterministic HTML/CSS/JavaScript summaries for structure and
   implementation coverage.
2. Treat screenshots and source excerpts as supporting evidence.
3. Treat agent-authored QA reports and delivery summaries as claims, not proof.
4. Mark dynamic behavior that cannot be established from static artifacts as a
   verification gap rather than inventing a runtime result.

## Quality contract

- The entry point and primary experience are represented coherently in the
  supplied artifacts.
- Required interactions have a credible implementation for state changes and
  visible feedback, with any unverified behavior called out explicitly.
- The main workflow has a reachable success, completion, or recovery path in the
  implementation when the request requires one.
- Statically identifiable syntax errors, missing resources, or broken primary
  controls are material functional defects.
- Layout and interaction sizing can be assessed from markup and styles, but no
  browser viewport measurement is claimed.
- Visual polish must be judged from the actual task and artifact evidence. Do not
  reward decorative complexity that does not improve the requested experience.
