<h1 align="center">VisualReview</h1>

<p align="center">Mark up screenshots of your web app and hand the marks to an AI agent as structured feedback</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3-3776AB?logo=python&logoColor=white" alt="Python 3">
  <img src="https://img.shields.io/badge/platform-macOS-000000?logo=apple" alt="macOS">
  <img src="https://img.shields.io/badge/version-1.0-6f42c1" alt="Version 1.0">
  <img src="https://img.shields.io/badge/license-MIT-blue" alt="MIT license">
</p>

Telling an AI "move the second card next to the first one and make the button blue" takes a paragraph. Pointing at it takes a second. VisualReview screenshots the pages of a running web app, opens them in a browser annotator, and writes what you marked to `feedback.json`: numbered point and box comments, regions you dragged to a new spot, page comments and one comment for the whole set. An agent reads that, changes the code, re-shoots only the changed pages, and opens the next round. The workflow is inspired by [EditHere](https://github.com/Inginnng/EditHere); VisualReview is an independent implementation and shares no code with it.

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

Pages behind a login: sign in once in a saved profile, then capture with it.

```bash
# Opens a normal Chrome window; sign in, then quit that Chrome (Cmd+Q)
python3 visual_review.py login --profile ~/.visual-review/myapp --url http://localhost:3000/login

python3 visual_review.py capture --dir .visual-review --base-url http://localhost:3000 --route /dashboard --profile ~/.visual-review/myapp
```

The profile holds your session cookies, so keep it outside the repo. Capture talks to Chrome over a private pipe, never an open port.

Annotator tools: **Point** (P), **Box** (R), **Move** (M: cut a region and drag it where it should go; the corner resizes, Shift keeps the ratio), **Select** (V). Delete removes the selected mark.

Marks are saved as you go (`draft.json` in the review folder). If the tab closes or `serve` stops before you press Done, run `serve` again and they come back; **Discard** clears them. Pressing Done removes the draft, and a re-capture (new round) leaves the old draft unused.

Before and after: when you re-capture a page you reviewed, the shot you reviewed is kept as `<id>.prev.png`. **Before** (B) shows it with the marks you made on it, and the side panel lists those marks with **Fixed** / **Not fixed** buttons. Your verdicts go into `feedback.json` as `previous_round`.

Options: `--size 390x844` for a mobile viewport, `--full-page` to shoot the whole page height instead of just the viewport (up to 16000px), `--wait 5000` to wait longer after the page loads, `--timeout` and `--no-open` on `serve`. Set `VISUAL_REVIEW_CHROME` to use a specific Chrome binary.

### Feedback format

`feedback.json` lists only pages you marked, commented on or judged; the rest are named in `untouched_pages`. Each annotation has `n`, `type` (`point`, `box` or `move`), `rect` (and `to` for `move`) in screenshot pixels, and `comment`. When capture could map the page, each mark also gets `targets`: up to 3 page elements under it, best first (`selector`, `tag`, `text`, `rect`), from the `<id>.elements.json` map capture writes beside each shot. Targets are a best guess from box overlap and selectors are not always unique. A reviewed page with marks also gets `<id>.annotated.png` with the numbered marks drawn on (`annotated_image` is `null` for a page with no new marks). A re-captured page you judged also gets `previous_round`: the `round` of the review and `results`, each old mark's `n`, `type`, `rect` (and `to`), `comment` and `status` (`fixed` or `not_fixed`). The full marks of every round stay in `feedback-round-N.json`.

## Requirements

- Python 3.9+ (stdlib only)
- Google Chrome Beta, Google Chrome or Chromium, for headless screenshots
- Tests: `python3 -m unittest discover -s tests`

## Tools catalog

Part of the private [SudarshanTechLabs Tools Catalog](https://github.com/SUDARSHANCHAUDHARI/ToolsCatalog), which tracks related utilities and portfolio readiness.

## About

I'm Sudarshan Kishor Chaudhari, a Senior Quality Engineer, Test Automation specialist, and AI systems builder based in Bangkok, Thailand.

I have 13+ years of experience in software quality engineering, working across SaaS, fintech, gaming, web, mobile, cloud, and digital signage platforms. My background combines hands-on test automation with QA leadership, test strategy, CI/CD, release quality, production investigation, and cross-platform validation.

Alongside my professional QA career, I run [SudarshanTechLabs](https://sudarshantechlabs.com/), my independent engineering and product lab where I design, build, test, and ship software across Android, web, AI, cybersecurity, developer tooling, and cross-platform applications.

### What I work on

- ⚙️ **Quality Engineering & Test Automation** — Playwright, Selenium, Cypress, Appium, API testing, automation frameworks, end-to-end testing, CI/CD, release gates, GitHub Actions, risk-based testing, and production validation
- 🤖 **AI Systems & Automation** — AI agents, multi-agent orchestration, MCP servers, AI-assisted QA, prompt tooling, developer workflows, automation systems, and Claude Code plugins
- 📱 **Mobile & Cross-Platform Applications** — Android applications built with Kotlin and Jetpack Compose, Google Play releases, automated build and publishing pipelines, and cross-platform development spanning iOS, web, Windows, and macOS
- 🌐 **Web Applications & Platforms** — Full-stack applications using Next.js, TypeScript, Firebase, Cloudflare, REST APIs, and modern web infrastructure
- 🛠️ **Developer Tooling & CLI Engineering** — Rust, Python, TypeScript, CLI utilities, multi-repository tooling, build automation, release tooling, and engineering productivity systems
- 🛡️ **Cybersecurity & Observability** — Threat detection, log analysis, security auditing, vulnerability assessment, monitoring, and security-focused developer tools
- 📺 **Digital Signage & Device Platforms** — Content validation, playback testing, device compatibility, production investigation, monitoring, and QA across diverse hardware and operating-system environments

My work sits at the intersection of quality engineering, automation, AI, and software development. I approach products with a QA mindset from the beginning: understanding failure modes, designing for testability, automating repetitive work, and building release confidence into the engineering process.

Through SudarshanTechLabs, I also build products and tools from idea to production, covering architecture, development, testing, CI/CD, release automation, monitoring, and ongoing maintenance.

🌐 [sudarshantechlabs.com](https://sudarshantechlabs.com/) · 💼 [LinkedIn](https://linkedin.com/in/sudarshan-chaudhari) · 🐙 [GitHub](https://github.com/SUDARSHANCHAUDHARI) · ✉️ [sunny.sudarshan@gmail.com](mailto:sunny.sudarshan@gmail.com)
