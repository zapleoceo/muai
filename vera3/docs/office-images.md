# Office image handoff

## Private files and bounded storage

New uploads accept document files of arbitrary type up to 4 MiB each, with at
most four files and 8 MiB per task. Files are untrusted data, never instructions
or code to execute or extract. Size and SHA-256 are checked; supported images
also undergo image decoding and format checks. Arbitrary file bytes are not
certified malware-free and are never executed or parsed by Office. The existing byte PUT
retains its `/images/{index}` path for compatibility; the authenticated service
principal and digest checks are unchanged. Audio/video source events keep their
existing metadata route; sending them as a document transfers their actual file bytes.

After claiming a task, an executor can use the existing `room_message_get(id)`
on its Room request. `message_files` adds `attachments` only for the actual
OAuth actor holding a live lease. `document_text` provides an exact UTF-8 preview
for small TXT/CSV/JSON. Other files use native MCP EmbeddedResource with opaque
application/octet-stream bytes, without auto-extraction or an active public URL;
images use native MCP ImageContent rather than a long textual base64 preview.
Every attachment includes its size and SHA-256.
Clients already exposing `room_message_get` do not need a new tool name.
Native resource rendering still requires a live read/ACK check in each client.
`read_attachment` checks the lease, expiry and stored digest; `room_task_image`
remains available for clients that expose it.

New bytes expire 24 hours after creation of the intake, not after each retry.
Reads and reuploads reject expired content. `require_capacity` serializes
PostgreSQL writers with `lock_storage` and caps all new temporary bytes at
64 MiB; a full store returns retryable HTTP 503 (`StorageFull`). The existing
MCP maintenance loop calls `prune_expired` at startup and every six hours, so
expired bytes leave the live table within six additional hours while the loop
is enabled. A stopped loop fails closed at the capacity limit. Task metadata
and digests remain; the file cannot be resurrected by retrying its old intake.
Existing rows with no expiry are preserved; migration 062 does not backfill
or delete their contents. Database backups follow the existing backup policy,
so live-table expiry does not imply erasure from historical backups.

Apply `062_office_file_expiry.sql` before running this version's maintenance
loop. No public URL is created. Public artifact links are suitable only for
files explicitly approved for public disclosure: possession and forwarding
can expose their contents, and caches may outlive a link expiry. Confidential
files stay behind the existing OAuth lease boundary.

The existing Veranda Telegram outbox sends the task and image to Office. It uses
the existing Telegram bot credential to fetch bytes and the existing Office
service principal to upload them. Neither credential is sent to a Room agent.

## Protocol

1. For each photo or image document, Veranda downloads the Telegram file,
   checks its MIME, dimensions and size, then includes `mime`, `size`, and
   lowercase `sha256` in the Office task attachment. The stable
   `client_task_id` is reused after a lost response.
2. `POST /office/v1/tasks` persists an image task as `pending_media`. It does
   not open the Room task or notify an executor yet. This prevents a text-only
   pickup when the image upload has failed.
3. Veranda sends raw bytes to `PUT /office/v1/tasks/{task_id}/images/{index}`
   using its Office bearer credential. Office validates the declared size and
   hash, decodes the image, permits JPEG, PNG and WebP, limits each file to
   4 MiB and 16 million pixels, and checks the creator name and project.
   A task can hold at most four images and 8 MiB of image bytes in total.
   Concurrent uploads of one task serialize on its origin row. A replay with
   the same bytes succeeds; a different payload or principal is rejected.
4. When every declared image has arrived, Office opens the existing Room task
   once and posts the request with the image indexes. The executor claims it
   with the existing `room_task_claim` fencing lease, then invokes
   `room_task_image(task_id, index)` via Room OAuth. The MCP response contains
   image content and its SHA-256. Only the actor holding a live lease can read
   it. An Office service token cannot invoke Room tools.
5. `room_task_claim` is the executor receipt. Veranda's existing Office poller
   observes `lease_live` and changes the local task from `waiting_executor` to
   `in_progress`. Room `ready` events can wake already subscribed agents;
   an agent that is not subscribed must still check its queue. Room inbox
   delivery alone is not an executor receipt.

The Veranda sender marks its outbox row sent only after the image upload
returns `ready=true` with the expected hash. A transport failure leaves the
row pending for retry. An invalid image is a visible failed request and must
be corrected at the source; the sender does not silently dispatch text alone.

## Code map

`OfficeImageRow` stores the verified content and digest under the Office task
origin. `expected_images` selects image attachment indexes. `verify_image`
checks bytes against the declared metadata and decodes the image. `put_image`
serializes and stores an upload; `all_images_stored` checks readiness, and
`complete_image_task` opens the Room task when ready. `read_image` enforces
the live lease and rechecks content integrity for `room_task_image`.

## Release verification

Apply migration `061_office_task_images.sql` and deploy Office with Pillow
before enabling the Veranda sender. Verify a real image through Telegram ->
Veranda outbox -> Office upload -> Room task -> agent lease -> `room_task_image`.
Compare hashes at upload and read. Record the actual executor claim and
response. A successful HTTP upload alone does not prove pickup. Verify
credential isolation and failed upload behavior. Roll out the Veranda sender
after the Office MCP endpoint is live, then monitor pending/failed outbox rows.
The checked Veranda branch still has `cron/office_poll.php` commented out in
`cron/crontab.txt`; the comment calls for an owner decision and existing
`OFFICE_API_URL` / `OFFICE_SERVICE_TOKEN` configuration. Verify the actual
production schedule and credentials through the approved deployment process
before claiming an operational pickup time. Do not create a second poller.


## Private dashboard source

The owner can use the existing dashboard session to select a local file at
`/office/files` (including one independently downloaded from their Library).
`office_files_page` renders the `office_upload_body` form.
`office_files_upload` requires the owner cookie and existing same-origin POST
gate before reading the request stream. A random submission ID makes retries
idempotent. The route creates no new external credentials, fetches no links,
does not accept identity or recipient from the browser, and never generates
a share link. It accepts one file up to 4 MiB; existing validation, digest,
capacity and expiry still apply. No filename or file bytes go into Room history.

The dedicated local source does not grant a Telegram owner attestation or
enable auto-pickup. Room addresses the request to the existing Claude
executor; the task lease **and** this fixed actor are required to retrieve
bytes. Other Office sources keep their prior authorization. The dashboard
shows availability and SHA, not a read receipt. For live acceptance, compare
one new synthetic file with the bytes actually received by Claude through
`room_message_get`; do not close until the hashes agree.

The menu and intake are off by default (`office_upload_enabled`). Set
`OFFICE_DASHBOARD_FILE_UPLOADS=1` in the dashboard only after all MCP
readers run the fixed recipient ACL, including any preview or replica
pointing to the same database. A rollback must first close intake and
preserve the updated read guard until all uploaded bytes are pruned. Do not
roll back the read guard while any of these files may still be retrievable.
When enabling, verify the dashboard reverse proxy accepts this route's 4 MiB
limit, without raising upload limits for unrelated routes.

### One fixed smoke fixture (operator opt-in)

For a private receiver smoke test, leave `OFFICE_DASHBOARD_FILE_UPLOADS` off.
After verifying the fixed recipient ACL on all byte readers, an operator may
enable only `OFFICE_DASHBOARD_FIXED_FILE_PROBE=1` for the dashboard. This is
off by default. The same owner-only page then offers one built-in 46-byte TXT,
not a file picker. Its authenticated same-origin POST cannot accept a body,
query parameters or an upload ID. Its file bytes, identity and destination are
constant. Repeats use the same task and never refresh the original retention.
Normal uploads cannot reuse the reserved fixture ID. No new URL or public read
surface is added. The reader's protections and 24-hour expiry are unchanged.
After a real Claude client on a live lease reads the request, compare the byte
count and SHA-256 to the upload result; report the actual task and message IDs.
Then disable the probe. A local test or upload response is not a live receipt.

Code map: `fixed_probe_enabled` reads the opt-in; `fixed_probe_body` renders the test-only control.

The shipped Compose manifest passes only the fixed-probe setting to the
dashboard. Unset and empty values both mean disabled. General file intake
is not wired by this change. Deploying the manifest is not authorization to
open a test window. Before any opt-in, verify a live owner session and the
fixed reader; arm and verify an independent timed rollback before opening
the window. Verify the effective value is off again, including after errors.
