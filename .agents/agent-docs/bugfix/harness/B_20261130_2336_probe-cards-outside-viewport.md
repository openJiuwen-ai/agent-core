---
id: B_20261130_2336_probe-cards-outside-viewport
title: browser_probe_cards hides result cards outside the viewport
type: B
author: Kanwal Mehreen
author_email: kanwalmehreen183@gmail.com
modules:
  - openjiuwen/harness/tools/browser_move/playwright_runtime
files:
  - openjiuwen/harness/tools/browser_move/playwright_runtime/probes.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/runtime.py
  - openjiuwen/harness/tools/browser_move/playwright_runtime/runtime_tools.py
  - tests/unit_tests/harness/tools/browser_move/test_browser_probe_cards.py
designs: []
design_note: Local correction to the coverage fields of an existing tool reply; one additive field, no new architecture.
---

# browser_probe_cards hides result cards outside the viewport

## Symptom and impact

`browser_probe_cards` defaults to `viewport_only=true`. On a results page with 15 cards and one
row of 4 inside a 1200x701 window, the reply was `count: 4, observed_count: 4, truncated: false,
limit_reached: false`. No field said that 11 more result cards exist. The tool description
presents `read_scope`, `truncated` and `limit_reached` as the coverage of the read, and the worker
prompt tells the model to use a card probe result as evidence for extraction and final reporting,
so a model asked for the cheapest of the 15 listings could answer from the first row.

Reported as GitHub issue 2470.

## Related design and current contract

No separate design. The contract is the tool description in `runtime_tools.py`
(`_PROBE_CARDS_DESC`): the coverage fields describe what the read covered. A reply that reads as
full coverage while cards were left out breaks that statement. `S_05_tools-contract.md` does not
list the fields of the card probe reply, so no spec invariant changed.

## Root cause and fix decision

The card probe script (`build_card_probe_js`) applied the window test inside `isVisible` while
candidates were collected. Cards outside the window never reached `total_candidates`,
`observed_count` or `truncated` (`resultItems.length > cards.length`), so `truncated` could only
report the `max_cards` cap.

Fix: after the cards are chosen, the script groups the returned cards by list (region), tag and
depth. In each group it counts rendered elements of the same shape and similar size that sit
above or below the window, and returns `outside_viewport: {above, below}`. `truncated` is also
true when that count is above zero. The runtime passes the field through next to `read_scope`
(`null` when `viewport_only=false`), and the tool description explains it.

Shape and size rules, each added because a simpler rule failed on a test layout:

- Several returned cards in a group: an element must carry every class token those cards share.
  If they share none (a unique class per card), no class is required.
- One returned card: any shared class token is enough, because the single visible card may carry
  a modifier such as `first`.
- The element's area must be within a factor of 3 of the group's median card area. This keeps
  pagers and promo boxes in the same list out of the count.

Rejected alternatives:

- Keep off-window candidates through the whole pipeline and split them at the end (the issue's
  first suggestion). It changes group counts, scoring and selector-cache decisions for the cards
  that are returned, so the same page could return different cards than before.
- Only add `page_position.pixels_below` to the reply (the issue's smaller step). It says the page
  continues but not whether more result cards are there, and leaves `truncated` false.
- First version of this fix, "same tag and at least one shared class": it missed cards with a
  unique class each (count 0 instead of 11) and counted a pager and a promo box that shared a
  utility class with the cards (13 instead of 11).

Card selection is unchanged: the count runs after selection and only reads the DOM.

## Regression evidence and scope

Candidate: working tree on develop `c96446ee1`. Environment: Linux, Python 3.11, headless
Chromium through Playwright (Python), viewport 1200x701. The generated script was run in the page
with a stand-in `page` object, not through the Playwright MCP server.

- Issue page, develop -> fix:
  default at top `truncated false` -> `true`, `outside_viewport {above 0, below 11}`;
  scrolled to 900 px -> `{0, 3}`; scrolled to the bottom -> `{8, 0}`;
  `query="tee 1"` -> `{0, 6}`; `viewport_only=false` unchanged, `outside_viewport null`.
- 24 generated layouts (no class, unique class per card, modifier classes, per-card wrappers,
  hidden cards, single column, table rows, article lists of varying height, a second
  recommendations list, pager and promo boxes inside the list, carousel, inner scroll container,
  sticky footer, sponsored cards, empty page, 2000 cards): the count equals the number of
  off-window cards measured from page geometry in all 24, the returned cards are identical to
  develop, and probe time is unchanged (2000 cards: 3460 ms on develop, 3480 ms with the fix).
- Unit tests: `test_build_card_probe_js_counts_cards_outside_viewport` and
  `test_runtime_probe_cards_reports_cards_outside_viewport` (2 cases) fail on develop and pass
  with the fix. `tests/unit_tests/harness/tools/browser_move/` plus
  `tests/unit_tests/harness/test_subagent_rail.py`: 1520 passed, 135 skipped.

Not verified: a live site, a run through the Playwright MCP server, and a full browser-agent run
with a model. The repository's node-based script parse test was skipped (node not installed);
the Chromium runs executed the same script. Re-verify if the candidate collection, region
detection or `resultItems` selection in `build_card_probe_js` changes.

## Defensive pattern and document sync

When a probe filters by window while collecting, its coverage fields must be computed from what
the filter removed as well as from what the cap removed. No AGENTS or spec text was changed; the
tool description is the model-visible contract and is updated in this change.

## Remaining work

- Cards hidden sideways (carousels) are not counted; only above and below.
- The count is a structural estimate and can be off on unusual markup.
- The `max_cards` cap mismatch noted in the issue (runtime clamps to 12, schema says 20, the
  English API doc says 50) is a separate problem and is not addressed here.
