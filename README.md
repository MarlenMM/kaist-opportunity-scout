# KAIST Opportunity Scout

[![Tests](https://github.com/MarlenMM/kaist-opportunity-scout/actions/workflows/tests.yml/badge.svg)](https://github.com/MarlenMM/kaist-opportunity-scout/actions/workflows/tests.yml)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-1a7f37.svg)](LICENSE)

**A $0, unattended daily digest of student opportunities across KAIST.** Each morning, the pipeline scans **81 campus announcement boards** (KAIST Portal and NewAra; **34** are allowlisted for evaluation) plus a **KAIST Dooray mailbox**, drops routine noise locally, evaluates surviving notices and attachments (Korean text, posters, PDFs, and `.hwp`/`.hwpx`/Office files) with a two-stage **Gemini** pipeline, and emails **one** concise English briefing containing only opportunities matching a configured student profile.

Built for international students at KAIST, where internships, scholarships, grants, and competitions are posted mainly in Korean across dozens of internal boards and often place deadlines, stipends, and eligibility rules only inside attached posters or Korean Hangul documents. On quiet days, zero emails are sent.

> **Unofficial project.** Not operated or endorsed by KAIST. Intended only for use with one's own KAIST account.

[By the numbers](#by-the-numbers) · [How it works](#how-it-works) · [Engineering decisions](#engineering-decisions) · [Getting started](#getting-started) · [Configuration](#configuration) · [Testing](#testing) · [Limitations](#limitations)

<p align="center">
  <img src="docs/images/digest_preview.png" width="560" alt="Rendered HTML briefing email showing two synthetic opportunity cards across KAIST Portal, NewAra, and KAIST Email plus a deadline-extension update row" />
</p>

*Synthetic preview rendered directly from `kaist_scout.digest.build_digest_email` using fictional sample announcements.*

## By the numbers

| | |
| --- | --- |
| **Operating cost** | **$0/month** — runs on GitHub Actions within Gemini free-tier quotas (no paid APIs, servers, or external databases) |
| **Sources unified** | **3** — KAIST Portal (**64** boards mapped, **25** allowlisted), KAIST NewAra (**17** boards mapped, **9** allowlisted), and a KAIST Dooray mailbox |
| **Deterministic pre-filter** | Rules derived from and checked against **17,588** historical campus posts (8,947 Portal + 8,641 NewAra, 2024–2026; campus-internal, so not included here); they drop routine notices locally in under 1 ms per title |
| **Dependencies & parsers** | **2** runtime Python packages (`google-genai`, `requests`); pure-Python stdlib parsers extract text and links from Korean OLE2 `.hwp` 5.0, `.hwpx`, `.docx`, `.pptx`, and `.xlsx` (keeping table rows in `.hwpx`, `.docx`, and `.xlsx`), extract `/URI` links from `.pdf`, and inspect PNG/JPEG/GIF/WebP/PDF headers |
| **Two-stage LLM evaluation** | Stage 1 `gemini-decision-1` gatekeeper (200 RPM, 10,000 RPD, rolling 60s **50K peak input TPM** sliding window) → Stage 2 structured-JSON cascade (`gemini-3.8-flash` → `3.6-flash` → `3.5-flash-lite`) |
| **Authentication** | Built-in passwordless **Kaikey Easy Login** across Portal, NewAra, and Dooray SAML, with static session cookies as the alternative |
| **Verification** | **157** offline unit and end-to-end tests (`requests.Session.request` blocked; zero network or credentials) + `ruff` lint CI |

**Stack:** Python 3.11+ (stdlib binary, XML, and HTML parsers) · `google-genai` · `requests` · Node.js (Kaikey SSO only, zero npm dependencies) · SMTP · GitHub Actions · `ruff` · `unittest`

## How it works

```mermaid
flowchart LR
    subgraph Sources
        P[KAIST Portal<br/>64 boards]
        N[NewAra<br/>17 boards]
        M[KAIST Mailbox<br/>Dooray SAML]
    end
    A[Kaikey SSO / Cookie Auth] -.-> P & N & M
    P & N --> C[Checkpointed Collectors<br/>48h+ adaptive catch-up]
    M --> R[Mail Register<br/>receipt-ordered scan]
    C --> F[4-Stage Pre-Filter<br/>allowlist · closed · rules · dedup]
    F --> D[HTML Clean + Media/Doc Parsing<br/>HWP/Office text · PDFs · posters]
    R --> D
    D --> S1[Stage 1: gemini-decision-1<br/>50K TPM sliding window]
    S1 -- approved / fallback --> S2[Stage 2: Flash Cascade<br/>3.8 → 3.6 → 3.5-lite]
    S1 -- rejected --> X[(Atomic State)]
    S2 --> K[Cross-Source & Bilingual<br/>Consolidation]
    K --> E[One HTML Digest<br/>via SMTP]
    E --> X
```

1. **Authenticate** (`login_provider.py`, `sessions.py`). Obtains independent authenticated sessions for Portal, NewAra, and Dooray via Kaikey SSO when `KAIKEY_STATE` is configured, falling back to browser session cookies otherwise.
2. **Collect** (`scout.py`, `mailbox.py`). Each source scans from its own last completed checkpoint (48-hour overlap by default, automatically expanded after downtime). Incomplete scans keep their previous checkpoint so nothing is skipped.
3. **Pre-filter** (`prefilter.py`). Drops non-opportunity boards, closed recruitments (including NewAra author self-comments), and deterministic board/eligibility exclusions, then canonicalizes titles so reposts and cross-posts are evaluated once using the richest copy.
4. **Extract** (`documents.py`, `text.py`). Fetches Korean and English bodies when both exist, strips CKEditor/HWP/Word HTML bloat while preserving tables and links, validates attachment magic bytes, extracts Office/HWP text and PDF `/URI` links, and deduplicates posters by SHA-256, server UUID, and resized aspect ratio.
5. **Evaluate** (`scout.py`, `prompts.py`). Stage 1 scores each candidate under a 50K peak input TPM sliding window; Stage 2 generates structured English cards and re-checks hard exclusions such as expired deadlines.
6. **Consolidate & deliver** (`scout.py`, `digest.py`). Merges cross-source and bilingual duplicates, appends deadline-extension updates and repeated-failure review items, sends one Gmail-safe HTML email (`< 90 KB` budget), and writes state atomically.

## Engineering decisions

### Staying within free-tier LLM limits without dropping notices
Running multimodal evaluation over an entire university's daily notice stream on free-tier Gemini limits (`20 RPD` on primary Flash tiers, `50K peak input TPM` on `gemini-decision-1`) requires strict budget control:

- **Cheap rules first:** The 4-stage pre-filter discards noise and cross-posts locally before any file download or model call.
- **High-throughput gatekeeper:** Stage 1 (`gemini-decision-1`, 10,000 RPD) rejects non-opportunities quickly using compacted text (`12,000` chars), a rolling 60-second 50K TPM sliding window (`45,000` safety budget), and a lenient fail-open rule (advances when probability `>= 0.35`, the class is `eligible_opportunity`, or Stage 1 is unavailable).
- **Resilient cascade and deferral:** Stage 2 cascades across `gemini-3.8-flash` → `3.6-flash` → `3.5-flash-lite` (`500 RPD`) with strict JSON schemas, per-model request pacing, 5-minute circuit-breaker outage cooldowns, and Pacific-time daily quota persistence. Quota exhaustion, timeouts, and outages keep notices queued for the next run rather than dropping them or approving them unchecked.

### Pure-Python parsing for Korean and Office attachments
Campus notices frequently place key details inside Korean Hangul (`.hwp`/`.hwpx`) or Office files, and internal endpoints sometimes return inaccurate metadata (such as `application/json` headers on inline JPEG thumbnails, or `.hwpx` archives uploaded with a `.png` extension).

- **Magic-byte inspection:** Every downloaded file is verified by binary header (`inspect_media_bytes`) before parsing or model submission, blocking HTML error pages and misnamed archives from causing `400 INVALID_ARGUMENT` errors.
- **Stdlib document parsers:** Text and hyperlinks (plus table rows in `.hwpx`, `.docx`, and `.xlsx`) are parsed directly in Python from OLE2 HWP 5.0 (`BodyText/Section*` + `%hlk` controls + `BinData`), OWPML `.hwpx`, `.docx`, `.pptx`, and `.xlsx` (including embedded posters when document prose is sparse).
- **Multimodal PDFs and posters:** Clickable `/URI` links are extracted from PDFs while the PDF binaries themselves are sent directly to Gemini alongside poster images (capped at 5 attachment scans, 2 inline images, 3 visual inputs, and `15 MB` per file). When inline visual bytes exceed `14 MB`, the largest files are uploaded via the Gemini Files API and deleted immediately after evaluation.

### Unattended authentication (Kaikey SSO & cookie fallback)
Static campus cookies expire frequently, and Dooray rejects reused Portal SSO cookies.

- **Kaikey Easy Login:** When `KAIKEY_STATE` is set, [`login_provider.py`](kaist_scout/login_provider.py) executes KAIST SSO `SEED-CBC` login encryption (using KAIST SSO's `seed.js` / `pad-ansix923-min.js`, cached per user at `0o600`) and PassNi Kaikey MFA challenge signing (`ECDSA P-256` and `RSA-OAEP-256` from Node.js built-in `crypto`, plus an in-repo `LEA-128-CBC` implementation; zero npm packages) independently for Portal, NewAra (with `0o600` cookie caching), and Dooray. Secrets are passed to `node` strictly through environment variables and stdin (never argv), and raised errors are sanitized.
- **Static cookie fallback:** Without `KAIKEY_STATE` (or if SSO fails), Portal and NewAra fall back to `KAIST_COOKIE` and `NEWARA_COOKIE`; the mailbox uses `DOORAY_COOKIE` only when `KAIKEY_STATE` is not set. A rejected Portal or NewAra session triggers an operator alert email (`ALERT_EMAIL`, default `SMTP_USER`), and a mailbox sign-in failure is logged while the other sources continue. Scan checkpoints are kept, so the next authenticated run catches up.
- **Credential scope:** `KAIKEY_STATE` contains the private key of an enrolled device and allows two-step sign-in without a prompt. It must be protected like a password, stored only in `.env` or repository secrets, and never used for another person's account.

### Read-only mailbox ingestion with privacy filters
Personal university email mixes public internship calls with grades, verification codes, and private replies.

- **Read-only & contract-validated:** [`mailbox.py`](kaist_scout/mailbox.py) allows only `GET` requests to an allowlist of Dooray web-client paths, enforces the exact SAML callback URL (`https://kaist.gov-dooray.com/idp/login/saml/process`) and configured `KAIST_EMAIL_ADDRESS`, and fails closed on schema or sort-order drift.
- **Pre-LLM privacy & prompt-injection defenses:** Outgoing, transactional, and personally addressed messages are excluded before any attachment download or model call. The model treats mail bodies as untrusted evidence, raw subjects and bodies are never stored in state or logs, tracking pixels and personalized URLs are stripped, and application links are rendered only when verified against the source message.
- **Crash-safe resume:** Scans freeze a receipt-time window, checkpoint each page, and relocate the frontier via exponential-then-binary search after interruptions so folder moves or deletions cannot skip unseen mail. Full design notes live in [`docs/mailbox-source.md`](docs/mailbox-source.md).

## Project layout

```text
kaist_scout/
├── scout.py           # Run loop: collectors, state persistence, two-stage Gemini evaluation, main()
├── prefilter.py       # 4-stage deterministic pre-filter, title canonicalization, duplicate ranking
├── documents.py       # Magic-byte validation, PDF URI extraction, pure-Python HWP/HWPX/Office parsers
├── text.py            # HTML-to-text cleaner (strips styling bloat, keeps links/tables) & EN/KO detection
├── prompts.py         # Profile-rendered Stage 1 and Stage 2 evaluation prompts
├── mailbox.py         # Read-only Dooray mailbox client, privacy filters, crash-safe mail register
├── digest.py          # Gmail-safe HTML digest renderer, deep-link builder, SMTP delivery & alerts
├── boards.py          # KAIST Portal and NewAra endpoints, 64 board routes, English display names
├── login_provider.py  # Automated Kaikey Easy Login SSO (Portal, NewAra, Dooray)
├── sessions.py        # Authenticated session probes, cookie parsing, login provider hook
├── settings.py        # Environment / .env / student profile loader
└── preflight.py       # Live mailbox contract check without AI calls, SMTP, or state writes
tests/                 # 157 offline unit and end-to-end tests (network blocked, no credentials)
docs/                  # Mailbox design notes and synthetic digest preview
```

## Getting started

Requires **Python 3.11+**, a [Gemini API key](https://ai.google.dev/), and **Node.js** (required only when using automated Kaikey SSO; no npm packages).

```bash
git clone https://github.com/MarlenMM/kaist-opportunity-scout.git
cd kaist-opportunity-scout
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env                    # configure API key, SMTP, recipients, and auth
cp profile.example.json profile.json    # describe the target student profile

python -m kaist_scout                   # run one full collection → evaluation → digest cycle
```

`.env`, `profile.json`, and `seen_posts.json` are git-ignored. Environment variables already set in the shell take precedence over `.env`.

### Student profile

Eligibility rules are rendered at runtime from `profile.json`, `SCOUT_STUDENT_PROFILE_FILE`, or inline JSON in `SCOUT_STUDENT_PROFILE`:

```json
{
  "name": "Alex Kim",
  "academic_standing": "Undergraduate student in 1st or 2nd year (or School of Freshman)",
  "nationality": "Vietnam",
  "majors": ["Computer Science", "Mathematics", "Industrial and Systems Engineering"],
  "scholarship": "a KAIST scholarship for international students that covers tuition"
}
```

Every field is optional. `name` never reaches Gemini; it is used locally to identify personally addressed (private) mail and to greet the operator in login-failure alert emails.

## Configuration

| Variable | Required | Purpose |
| --- | --- | --- |
| `GEMINI_API_KEY` | yes | Gemini API key. |
| `SMTP_USER`, `SMTP_PASS` | yes | Sending account (Gmail app password by default). Without them the digest stays queued. |
| `TO_EMAIL` | yes | Comma- or semicolon-separated digest recipients. |
| `ALERT_EMAIL` | | Login-failure alert recipient (defaults to `SMTP_USER`). |
| `SMTP_HOST`, `SMTP_PORT` | | SMTP server and port (default `smtp.gmail.com:587`, STARTTLS). |
| `SCOUT_STUDENT_PROFILE` / `SCOUT_STUDENT_PROFILE_FILE` | | Target student profile JSON or file path (`./profile.json` is auto-loaded if present). |
| `KAIKEY_STATE` | | Enrolled Kaikey device JSON (`device_id`, `device_cd`, and `site` keys) for passwordless SSO across all 3 sources (requires Node.js). |
| `KAIST_SSO_USER_ID`, `KAIST_DEVICE_CD` | | Optional local overrides if omitted from `KAIKEY_STATE`. |
| `KAIST_COOKIE`, `NEWARA_COOKIE`, `DOORAY_COOKIE` | | Browser session cookies: Portal and NewAra use them when SSO is unset or fails, Dooray mail only when `KAIKEY_STATE` is unset. |
| `KAIST_EMAIL_ADDRESS` | | Enables the Dooray mailbox source; the authenticated account must match it exactly. |
| `KAIST_EMAIL_ENABLED` | | Set `false` to pause the mailbox source while preserving its register (default `true`). |
| `KAIST_EMAIL_INITIAL_DAYS` | | Initial lookback window in days on the first mailbox scan (default `7`). |
| `SCOUT_RUN_KIND` | | `primary`, `backup`, or `manual` (default `manual`); `backup` exits early if today's primary run finished with no backlog. |
| `SCOUT_RUN_BUDGET_SECONDS` | | Overall processing time budget per run (default `1500`). Unfinished work stays queued. |
| `SCOUT_AI_REQUEST_TIMEOUT_SECONDS` | | Per-request timeout for Stage 2 Flash models (default `120`). |
| `SCOUT_AI_NOTICE_BUDGET_SECONDS` | | Total AI evaluation time budget per announcement (default `360`). |
| `SCOUT_DECISION_TIMEOUT_SECONDS` | | Per-request timeout for Stage 1 `gemini-decision-1` (default `45`). |
| `GEMINI_THINKING_LEVEL` | | Thinking level for Stage 2 Flash models (default `medium`). |
| `SCOUT_STATE_FILE` | | Path to the persisted run-state JSON file (default `seen_posts.json`). |

## Running on GitHub Actions

[`.github/workflows/scout.yml`](.github/workflows/scout.yml) runs the scout unattended and commits the updated `seen_posts.json` run state back to the repository.

Because `seen_posts.json` contains private mailbox register metadata, the workflow includes a `guard` job that checks repository visibility and **skips execution in any public repository**. In this public repository, `schedule:` is also commented out so the Actions tab stays clean. To deploy:

1. Create a **private** copy of this repository.
2. Uncomment the `schedule:` block in [`.github/workflows/scout.yml`](.github/workflows/scout.yml) for daily runs at **05:17 KST** (primary) and **06:43 KST** (backup).
3. Add the required variables above as repository secrets (`SCOUT_STUDENT_PROFILE` for the profile JSON, plus `KAIKEY_STATE` or cookie secrets).
4. Optionally run the workflow manually with `mode: email-preflight` to verify Kaikey SSO and Dooray mailbox contracts without model calls, SMTP, or state writes.

[`.github/workflows/tests.yml`](.github/workflows/tests.yml) runs `ruff check .` and the offline test suite on every push, pull request, and manual dispatch.

## Testing

```bash
pip install -r requirements.txt ruff
ruff check .
python -m unittest discover -s tests -v
```

The suite contains **157 offline tests** (`requests.Session.request` is blocked in every test; zero network calls and zero credentials required), covering:

- **Kaikey SSO & configuration:** state loading, identity validation, secret-safe Node.js error sanitization, `0o600` cookie caching, `.env` parsing, profile validation, and cookie fallbacks.
- **Pre-filter & document parsing:** board allowlists, closed markers, NewAra author self-comments, title canonicalization, magic-byte sniffing, PDF `/URI` extraction, pure-Python `.docx`/`.hwpx`/`.pptx`/`.xlsx` extraction, and HTML/bilingual text cleaning.
- **Two-stage Gemini evaluation:** `gemini-decision-1` gatekeeping, rolling 60s 50K peak input TPM sliding window, links-only PDF retention, Flash cascade fallbacks, bounded timeouts, and outage cooldowns.
- **Mailbox register & end-to-end runs:** receipt-ordered pagination, exponential-then-binary frontier recovery, privacy filters, prompt-injection output validation, cross-source deduplication, and full `main()` runs under simulated outages and SMTP failures.

Live mailbox contract check (no model calls, SMTP, or state writes):

```bash
python -m kaist_scout.preflight
```

## Limitations

- This is a daily discovery aid, not an exhaustive institutional catalog. Board allowlists, attachment caps (5 files, 3 visual inputs, `15 MB` per file), heuristic deduplication, and model judgment can miss or misclassify an edge-case announcement.
- KAIST Portal, NewAra, Dooray, and Kaikey SSO are accessed through internal web-client JSON and SAML endpoints rather than guaranteed public APIs. Response contracts are validated so upstream changes fail loudly instead of silently sending empty digests, but upstream protocol updates may require adapter changes.
- Default Stage 3A pre-filters assume an international undergraduate profile (dropping graduate/postdoc-only and Korean-citizen-only NewAra posts locally), and `kaist_scout/prompts.py` lists default CS/AI/tech priority topics alongside the configured `majors`. Adapting the pipeline for graduate or Korean-speaking users requires adjusting those filter rules.
- Mail that passes the privacy filters is sent to the Gemini API. Under the [free-tier terms](https://ai.google.dev/gemini-api/terms), Google may use submitted content to improve its products and human reviewers may read it, so mailbox ingestion is best paired with a paid tier or left disabled (`KAIST_EMAIL_ADDRESS` unset).
- SMTP delivery and the subsequent state commit are not a distributed transaction. A crash immediately after SMTP acceptance can produce one duplicate email on the following run; the pipeline accepts a rare duplicate rather than silently losing an opportunity.

## License

Licensed under the [MIT License](LICENSE).
