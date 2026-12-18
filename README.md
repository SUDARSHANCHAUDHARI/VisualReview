<h1 align="center">VisualReview</h1>

<p align="center">Mark up screenshots of your web app and hand the marks to an AI agent as structured feedback</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3-3776AB?logo=python&logoColor=white" alt="Python 3">
  <img src="https://img.shields.io/badge/platform-macOS-000000?logo=apple" alt="macOS">
  <img src="https://img.shields.io/badge/version-1.0-6f42c1" alt="Version 1.0">
  <img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT license">
</p>

Telling an AI "move the second card next to the first one and make the button blue" takes a paragraph. Pointing at it takes a second. VisualReview screenshots the pages of a running web app, opens them in a browser annotator, and writes what you marked to `feedback.json`: numbered point and box comments, regions you dragged to a new spot, page comments and one comment for the whole set. An agent reads that, changes the code, re-shoots only the changed pages, and opens the next round.

## Screenshot

<!-- Add a screenshot at docs/screenshot.png, then uncomment:
<p align="center"><img src="docs/screenshot.png" alt="VisualReview screenshot" width="640"></p>
-->
_Screenshot coming soon._

## Installation

```bash
git clone https://github.com/SUDARSHANCHAUDHARI/VisualReview.git
```

No packages to install. For agent use, link the skill into your Claude Code skills folder:

```bash
ln -s "$PWD/VisualReview/skill/visual-review" ~/.claude/skills/visual-review
```

## Usage

```bash
# 1. Screenshot pages of a running app (repeat --route per page)
python3 visual_review.py capture --dir .visual-review --base-url http://localhost:3000 --route / --route /settings

# 2. Open the annotator; blocks until you press Done, then prints the feedback path
python3 visual_review.py serve --dir .visual-review

# 3. After changes, re-shoot only what changed (round 2; old feedback is archived)
python3 visual_review.py capture --dir .visual-review --route /settings
```

Annotator tools: **Point** (P), **Box** (R), **Move** (M: cut a region and drag it where it should go; the corner resizes, Shift keeps the ratio), **Select** (V). Delete removes the selected mark.

Options: `--size 390x844` for a mobile viewport, `--wait 5000` for slow pages, `--timeout` and `--no-open` on `serve`. Set `VISUAL_REVIEW_CHROME` to use a specific Chrome binary.

## Feedback format

`feedback.json` lists only pages that have marks; the rest are named in `untouched_pages`. Each annotation has `n`, `type` (`point`, `box` or `move`), `rect` (and `to` for `move`) in screenshot pixels, and `comment`. A reviewed page with marks also gets `<id>.annotated.png` with the numbered marks drawn on (`annotated_image` is `null` for a page with only a page comment).

## Requirements

- Python 3.9+ (stdlib only)
- Google Chrome Beta, Google Chrome or Chromium, for headless screenshots
- Tests: `python3 -m unittest discover -s tests`

## Credits

The workflow is inspired by [EditHere](https://github.com/Inginnng/EditHere). VisualReview is an independent implementation and shares no code with it.

## Tools catalog

Part of the private [SudarshanTechLabs Tools Catalog](https://github.com/SUDARSHANCHAUDHARI/ToolsCatalog), which tracks related utilities and portfolio readiness.
