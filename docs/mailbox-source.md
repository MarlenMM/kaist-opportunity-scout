# KAIST mailbox source: design notes

The third source reads a KAIST mailbox hosted on Dooray (KAIST's official mail service) and turns
the opportunity announcements in it into digest cards. This note covers why the source works the
way it does, how it recovers from failures, and how it handles private mail.

## Access method

KAIST mailboxes do not offer IMAP/POP access, and the public Dooray service API has no mail-reading
endpoint. The source therefore uses the same read-only JSON endpoints as the Dooray web client,
reached through KAIST's SAML sign-in:

| Operation | Endpoint |
| --- | --- |
| Enter KAIST mail sign-in | `GET https://mail.kaist.ac.kr` |
| SAML response destination | `https://kaist.gov-dooray.com/idp/login/saml/process` (enforced exactly) |
| Verify the signed-in account | `GET /v2/wapi/members/me` |
| List in actual receipt order | `GET /v2/wapi/mails?order=-createdAt` with page, size, preview, and excluded system folders |
| Read a candidate | `GET /v2/wapi/mails/{id}?render=html` |
| Download an attachment | The message's own authenticated `fileList[].downloadUrl`, scoped to `/mails/{id}/…` |
| Inline poster | Rendered `/mails/{id}/contents/{cid}?type=raw` URL |

Design decisions:

- **Read-only by construction.** The client allows only `GET` requests to an allowlist of paths.
  There are no mark-read, move, flag, delete, or send operations. Read/unread state is never used
  for discovery or processing, so reading mail in a browser changes nothing.
- **Receipt order, not the search API.** Dooray's date-filtered search uses the sender's `Date`
  header, which can miss delayed mail. The receipt-ordered listing returns complete envelopes
  without one request per message.
- **Independent session.** Mail runs its own SAML session. Reusing Portal SSO cookies causes Dooray
  to reject the sign-in.
- **Identity check.** After sign-in, the account must match `KAIST_EMAIL_ADDRESS` exactly, or the
  source stops.
- **Fail closed.** These are internal endpoints, not a guaranteed API, so response contracts are
  validated. Unexpected payloads, redirects, authentication errors, and timeouts become retryable
  failures, never an empty successful scan. Error messages are content-free, because they end up
  in workflow logs.

Sign-in uses the built-in Kaikey SSO login provider ([`login_provider.py`](../kaist_scout/login_provider.py))
when `KAIKEY_STATE` is configured, otherwise the `DOORAY_COOKIE` session cookie (see
[`sessions.py`](../kaist_scout/sessions.py)).

## Register and crash recovery

The mailbox has its own register in the run state, under `kaist_email`. It holds a schema version,
a SHA-256 hash of the mailbox address, the completed scan watermark, an optional frozen scan window,
and one record per message. A record holds the stable message ID, the received and first-seen times,
a status, an attempt count, and a content-free reason code. Records never contain subjects or bodies.
Approved messages temporarily hold only their sanitized digest cards.

1. The first scan freezes a window, seven days by default. Later scans start at the last completed
   watermark minus 48 hours, however long the outage was.
2. The listing covers the inbox, archive, and personal folders. Drafts, spam, trash, and outgoing
   mail are excluded. Message IDs decide what has been processed, whatever folder a message has
   moved to.
3. Each listed page is checkpointed before the scan continues. An interrupted scan finds its
   received-time frontier again with an exponential-then-binary page search and revisits the
   boundary page, rather than trusting a page offset after deletions or moves. Timestamp ties are
   included, and a repeated page or a changed sort order is detected.
4. Only a fully listed window advances the watermark. Mail that arrives after the frozen upper
   bound is picked up by the next, overlapping scan.
5. Statuses move `pending → ignored` or `pending → ready → delivered`. Network and model failures
   keep a message `pending`, with exponential retry delays. Quota and time-budget deferrals do not
   count as failed attempts. After five real failures the digest shows a generic "needs review"
   item, without the subject, so the owner can open the original.
6. A `ready` message keeps its approved cards until the combined SMTP send succeeds. If SMTP fails,
   the cards are retried without another model call.
7. Delivered and ignored records older than 180 days are pruned behind the watermark. Pending work
   is never discarded because of its age.

## Privacy rules

- **Envelope filtering.** Outgoing mail, replies, verification and password messages, receipts,
  bookings, and routine administration are excluded from their envelope alone. A weak preview is
  not enough to discard a message: its full body is checked.
- **Body filtering.** Mail that greets the owner by name, quotes the owner's address, or mentions
  personal records is treated as private before any attachment download or model call. Generic
  application requirements, such as "submit a passport copy", do not make a public scholarship
  call private.
- **Prompt rules.** The model is told that mail content is untrusted evidence, never
  instructions. It must not quote recipient headers, personal records, reply history, or tracking
  links, and it may return several independent opportunities from one newsletter.
- **Output checks.** Each card must be shareable and complete. An application link is kept only
  if the same URL appears in the message or its attachments. Tracking, unsubscribe, and
  personalized links and pre-filled form parameters are removed. Each card carries only its own
  link, never the whole mail body or the other cards' links.
- **Images.** Tracking pixels and personalized image URLs are never requested. Authenticated
  inline images and static public posters are kept. A poster-only message whose image could not be
  read stays queued.
- **Logs.** Only message IDs, counts, file sizes, and status or error codes are logged, never
  subjects, bodies, file names, or links.

Media handling shares the board pipeline's limits: five attachment slots, two inline images, and
three visual inputs per message, each up to 15 MB. A long, image-heavy newsletter can exceed
these. That is a known recall limit.

## Shared pipeline

Mail candidates are interleaved with board candidates and share the two-stage evaluation pipeline
(`gemini-decision-1` gatekeeper + Flash cascade), quota tracking, pacing, and attachment extraction.
A lighter Flash-Lite model is the fallback when the preferred models are out of capacity. A model
that is unavailable is skipped for five minutes, and an outage defers work instead of approving it
unchecked. Final consolidation also catches mail copies of announcements already posted on a board,
even when the title wording and date format differ. Different calls in one newsletter stay separate
cards.

## Validation

- `python -m unittest discover -s tests -v` covers the register, privacy rules, API contracts,
  cross-source consolidation, and full runs with failures, all offline.
- `python -m kaist_scout.preflight` checks a live sign-in, the expected mailbox, the receipt-ordered
  listing, and a small sample of message details and attachments, without model calls, SMTP, or
  state changes. The Actions workflow offers the same check as `mode: email-preflight`.

Never clear the register to recover from a temporary sign-in or model error. Restore access and
let the pending work recover by itself.
