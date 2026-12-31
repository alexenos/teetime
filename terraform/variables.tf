variable "project_id" {
  description = "GCP project ID"
  type        = string
}

variable "region" {
  description = "GCP region for resources"
  type        = string
  default     = "us-central1"
}

variable "github_owner" {
  description = "GitHub repository owner"
  type        = string
  default     = "alexenos"
}

variable "github_repo" {
  description = "GitHub repository name"
  type        = string
  default     = "teetime"
}

variable "github_branch" {
  description = "GitHub branch to trigger deployments"
  type        = string
  default     = "main"
}

variable "cloud_run_memory" {
  description = <<-EOT
    Memory allocation for Cloud Run service.

    Headless Chrome peaks around 1 GiB on its own while a booking page with
    150+ slots is loaded, on top of the always-on FastAPI process and Discord
    gateway. At 1Gi the container was OOM-killed mid-booking (2026-08-02),
    losing the result notification. Do not lower this below 2Gi.
  EOT
  type        = string
  default     = "2Gi"

  # The default only applies when a caller omits the variable; a tfvars override
  # could still set 1Gi and silently reintroduce the OOM. Reject that outright.
  #
  # Normalises to MiB and compares once. Written as a single try() because
  # Terraform does not guarantee short-circuit evaluation of && - a malformed
  # value must fall through to false rather than erroring out of the check
  # itself. Avoids endswith(), which needs Terraform 1.3 (this module allows 1.0).
  validation {
    condition = try(
      tonumber(regex("^([0-9]+)(Mi|Gi)$", var.cloud_run_memory)[0]) *
      (regex("^([0-9]+)(Mi|Gi)$", var.cloud_run_memory)[1] == "Gi" ? 1024 : 1) >= 2048,
      false
    )
    error_message = "cloud_run_memory must be at least 2Gi (or 2048Mi), formatted like \"2Gi\" or \"2048Mi\". Headless Chrome OOM-killed the container at 1Gi, losing the booking result."
  }
}

variable "cloud_run_cpu" {
  description = "CPU allocation for Cloud Run service"
  type        = string
  default     = "1"
}

variable "cloud_run_max_instances" {
  description = <<-EOT
    Maximum number of Cloud Run instances.

    Must be exactly 1 while messaging_channel="discord": the gateway holds a
    persistent WebSocket, and a second instance would open a second session
    on the same bot token and double-process every message (enforced by a
    precondition on the Cloud Run service). Now that the live channel is
    Telegram (issue #201), nothing else in this app depends on a single
    instance, but there's also no reason yet to scale beyond one - kept at 1
    until there's an actual need to raise it.
  EOT
  type        = number
  default     = 1
}

variable "cloud_run_min_instances" {
  description = <<-EOT
    Minimum number of Cloud Run instances.

    Must be exactly 1 while messaging_channel="discord": the gateway needs an
    always-on instance to keep its WebSocket connected, and with
    cpu_idle=false that billed roughly USD 50/month for 1 vCPU + 1GiB
    (enforced by a precondition on the Cloud Run service).

    0 now that the live channel is Telegram (issue #201): inbound updates
    arrive as HTTP webhooks, so the service can scale to zero between them.
    See cloud_run_max_instances and the 6:27 AM warm-up scheduler job, which
    exists to absorb the resulting cold start ahead of the 6:28 AM race
    trigger.
  EOT
  type        = number
  default     = 0
}

variable "timezone" {
  # Read only by the Cloud Scheduler jobs' time_zone, so their crons are in CT.
  # The app does not read it: app/utils/timezone.py fixes CT as America/Chicago
  # (#468), and tests/test_terraform_defaults.py keeps the two in step.
  description = "Time zone of the Cloud Scheduler crons; must match CTDateTime.CT_TZ"
  type        = string
  default     = "America/Chicago"
}

variable "booking_open_hour" {
  description = "Hour when booking opens (24-hour format)"
  type        = number
  default     = 6
}

variable "booking_open_minute" {
  description = "Minute when booking opens"
  type        = number
  default     = 30
}

variable "days_in_advance" {
  description = "Number of days in advance bookings can be made"
  type        = number
  default     = 7
}

variable "enable_cloud_sql" {
  description = "Enable Cloud SQL PostgreSQL instance (adds ~$7-10/month)"
  type        = bool
  default     = true
}

variable "enable_firestore" {
  description = "Create the Firestore database run beside Cloud SQL (issue #168). Nothing uses it until the shadow-write PR."
  type        = bool
  default     = true
}

variable "cloud_sql_tier" {
  description = "Cloud SQL instance tier"
  type        = string
  default     = "db-f1-micro"
}

variable "cloud_sql_disk_size" {
  description = "Cloud SQL disk size in GB"
  type        = number
  default     = 10
}

variable "container_image" {
  description = "Container image to deploy (passed from Cloud Build)"
  type        = string
  default     = ""
}

variable "messaging_channel" {
  description = <<-EOT
    Where a conversation with no channel recorded of its own is answered:
    "telegram" (default, HTTP webhooks, no always-on instance needed),
    or "discord" (gateway runs in-process, requires min/max instances = 1 -
    see cloud_run_min_instances). Twilio was removed (#178). CPU allocation
    does not depend on this: cpu_idle is false for every channel (main.tf).

    Telegram itself is controlled independently by telegram_enabled; this
    variable only decides the fallback channel and, for "discord" alone,
    forces the Cloud Run instance settings above (issue #201).
  EOT
  type        = string
  default     = "telegram"

  validation {
    # Matched exactly (not case-folded) by the "discord" checks in main.tf
    # and settings.messaging_channel in the app, so a near-miss like "Discord"
    # would silently run with no gateway at all.
    condition     = contains(["discord", "telegram"], var.messaging_channel)
    error_message = "messaging_channel must be exactly \"discord\" or \"telegram\" (lowercase)."
  }
}

variable "telegram_enabled" {
  description = <<-EOT
    Expose the Telegram credentials to the running service and register its
    inbound webhook.

    Independent of messaging_channel, so Telegram can be exercised end to end
    while Discord is still the live channel. Unlike Discord, Telegram needs no
    always-on instance: updates arrive as HTTP webhooks rather than over a
    persistent socket, so enabling this costs nothing on its own.

    Create versions for TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_USER_IDS and
    TELEGRAM_WEBHOOK_SECRET in Secret Manager BEFORE setting this to true.
    Terraform creates those secrets empty, and a Cloud Run revision that
    references a secret with no version fails to deploy. See
    operations/telegram-setup.md.
  EOT
  type        = bool
  default     = true
}

variable "credential_store_enabled" {
  description = <<-EOT
    Expose CREDENTIAL_ENCRYPTION_KEY to the running service.

    On: friends are being onboarded with their own Walden logins (issue #179),
    and a stored row is unreadable without this key mounted. Nothing decrypts
    until a booking actually runs, so a missing key does not fail the deploy -
    it fails the 06:30 attempt, days after the request was accepted.

    Ordering still matters when re-creating this project from scratch: Terraform
    creates the secret empty, and a Cloud Run revision referencing a secret with
    no version fails to deploy, so the CREDENTIAL_ENCRYPTION_KEY version has to
    exist BEFORE this is true (see README.md) - the same failure mode as
    telegram_enabled below. With no credential rows stored, the single global
    WALDEN_MEMBER_NUMBER/WALDEN_PASSWORD account keeps working exactly as
    before, unaffected by this flag.
  EOT
  type        = bool
  default     = true
}

variable "telegram_group_access_enabled" {
  description = <<-EOT
    Expose TELEGRAM_MEMBERS_CHAT_ID to the running service, so that anyone in
    the members' Telegram group may use the bot (issue #239), in addition to
    TELEGRAM_ALLOWED_USER_IDS.

    On: letting a member in is approving their request to join the group - no
    allowlist version, no redeploy. Leaving the group, or being removed, cancels
    their pending bookings and deletes their stored Walden login.

    REQUIRES telegram_enabled = true (enforced by a precondition on the Cloud
    Run service).

    Ordering matters for the same mechanical reason as credential_store_enabled
    and admin_proxy_enabled: Terraform creates the secret empty, and a Cloud Run
    revision referencing a secret with no version fails to deploy. Set up the
    group and add the TELEGRAM_MEMBERS_CHAT_ID version BEFORE setting this to
    true - see "Members group" in operations/telegram-setup.md.

    Off, the allowlist is the only way in, exactly as before.

    On since 2026-10-03: the members group exists with the bot as an admin,
    and TELEGRAM_MEMBERS_CHAT_ID has its version.
  EOT
  type        = bool
  default     = true
}

variable "credential_kms_enabled" {
  description = <<-EOT
    Write member Walden logins with the Cloud KMS key in terraform/kms.tf
    instead of the hand-made Fernet key (issue #242), by passing its name to the
    service, racer and observer as CREDENTIAL_KMS_KEY.

    The key, its IAM grants and the KMS audit logging are created whether or
    not this is on. Turn it on once an apply has created them - read the build
    log for the google_kms_crypto_key creation (CLAUDE.md) - because an app
    told about a key it cannot yet use fails every login it saves.

    On, new logins are written with KMS; logins already stored with the Fernet
    key keep decrypting with it until they are re-entered. See "Moving logins
    to the KMS key" in operations/credential-encryption.md for the rest of the
    migration, ending with deleting CREDENTIAL_ENCRYPTION_KEY.

    Off, everything works exactly as before this change.

    On since 2026-10-03: #255's apply created the key, its grants and the KMS
    audit config (build log 18:57Z, "6 added, 3 changed, 0 destroyed").
  EOT
  type        = bool
  default     = true
}

variable "admin_proxy_enabled" {
  description = <<-EOT
    Expose TELEGRAM_ADMIN_USER_ID to the running service, letting one
    designated Telegram account book on a friend's behalf (issue #185):
    "for @alex book 9/12 at 8a".

    REQUIRES credential_store_enabled = true (enforced by a precondition on
    the Cloud Run service). Proxy booking resolves its target from the
    per-friend credential store and books under that friend's login, so
    without CREDENTIAL_ENCRYPTION_KEY mounted every proxy booking fails when
    it tries to decrypt one - at 06:30, days after the booking was accepted,
    since nothing decrypts until the attempt runs.

    On: TELEGRAM_ADMIN_USER_ID has an enabled version, and the admin books on
    behalf of family members who each hold their own Walden membership.

    Note what this costs the admin account itself: with this on, every booking
    it makes is intercepted and asked "for which user?", because it has no
    Walden login of its own and must never fall back to the shared one. The
    admin cannot book for itself unless it is also a target in the credential
    store.

    Ordering matters when re-creating this from scratch, for the same mechanical
    reason as credential_store_enabled above: Terraform creates the secret
    empty, and a Cloud Run revision referencing a secret with no version fails
    to deploy. Create the TELEGRAM_ADMIN_USER_ID version BEFORE setting this
    to true.

    The admin ID must ALSO be in TELEGRAM_ALLOWED_USER_IDS - the allowlist is
    checked first on every inbound update, so an admin missing from it is
    simply ignored. The app logs a warning at startup when that is the case.

    Unset, every user books only for themselves, exactly as before. The admin
    account has no Walden login of its own by design and never falls back to
    the shared global account, so turning this off removes a capability rather
    than changing how any other user's booking runs.
  EOT
  type        = bool
  default     = true
}

variable "log_level" {
  description = "Application log level (DEBUG to see BOOKING_DEBUG messages)"
  type        = string
  default     = "INFO"
}

variable "walden_direct_http_booking" {
  description = <<-EOT
    Run the booking chain as direct PrimeFaces HTTP calls instead of browser
    clicks. Login, navigation and slot discovery still run in Chrome; only the
    chain itself moves to HTTP, and a failure before the reservation is
    submitted falls back to the JavaScript chain.

    On, so the path can be validated against the live site off-race:
    ad-hoc bookings run the same batch path as the race. Set it to false to
    revert to the browser chain everywhere.
  EOT
  type        = bool
  default     = true
}

variable "walden_refresh_view_at_window" {
  description = <<-EOT
    Re-render the tee sheet at 6:30:00 and fire Reserve against that render,
    instead of against the one the request was staged from ~60s earlier.

    Off, having been tried. It was built on the reading that the club refuses a
    Reserve staged before the window for being stale. On 2026-08-07 it worked
    exactly as designed - fresh sheet, countdown gone, 86 of 87 rows offering a
    Reserve - and the club refused anyway, with the same ViewState and component
    id the staged request already carried. It cost 730ms of a race decided in
    the first second and changed no byte of the request.

    Turn on only if a morning shows a genuine stale-view refusal.
  EOT
  type        = bool
  default     = false
}

variable "walden_adhoc_execute_delay_s" {
  description = <<-EOT
    Seconds an ad-hoc booking waits before firing Reserve, instead of firing as
    soon as the tee sheet is staged.

    The wait is the point. Every timed-path behaviour - slot pre-location,
    clock-skew probing, the precision wait, and a session left to age before
    Reserve goes out - is gated on execute_at being set, not on the hour being
    06:30. Firing ad-hoc immediately left the machinery that decides the only
    booking that matters exercised once a day, unobserved, against slots a
    dozen members were racing us for.

    With a delay, a Tuesday-afternoon booking nobody wants runs the whole race
    path, where a refusal cannot be another member and so is one we caused.

    90s brackets the ~68s the 6:30 job stages ahead. Sweep it (15/60/120/300)
    to find out whether refusals track the length of the wait. 0 restores the
    old fire-immediately behaviour.
  EOT
  type        = number
  default     = 90

  validation {
    # Whole seconds, and not negative. The setting is read into an `int`, so a
    # fractional value reaches the container as "90.5" and stops it booting -
    # a deploy-time failure for something a plan can catch. The upper bound is
    # a sanity rail: past ten minutes the ad-hoc booking has stopped being a
    # booking, and Cloud Run's request budget is not the place to find out.
    condition     = var.walden_adhoc_execute_delay_s == floor(var.walden_adhoc_execute_delay_s) && var.walden_adhoc_execute_delay_s >= 0 && var.walden_adhoc_execute_delay_s <= 600
    error_message = "walden_adhoc_execute_delay_s must be a whole number of seconds between 0 and 600."
  }
}

variable "walden_adhoc_untimed_retry" {
  description = <<-EOT
    After an ad-hoc booking is refused on the timed path, re-attempt it on the
    untimed one - a fresh session firing Reserve at once, which is what ad-hoc
    bookings did before the delay existed.

    Keeps ad-hoc bookings working while the timed path is under suspicion, and
    turns each one into a controlled pair: same tee time, same day, same code,
    minutes apart, differing only in the wait. A timed refusal that clears on
    the untimed retry is the comparison that says what the club's "blocked by
    another user" actually means.

    Only results known to have reserved nothing are retried, so a Reserve whose
    outcome could not be established is never sent twice.
  EOT
  type        = bool
  default     = true
}

variable "walden_measure_clock_skew" {
  description = <<-EOT
    Probe the club's clock while staging, and send the Reserve early enough to
    *arrive* as the booking window opens rather than to leave then.

    Two things sit between us and the window and both run against us: the club's
    clock reaches 06:30:00 before ours does, and the request still has to fly
    there. Firing at our own 06:30:00.000 has been landing something like half a
    second into a window members have been clicking into since it opened.

    On. The lead is measured rather than assumed and clamped in the booker, and
    a failed measurement sends unled, so the downside is bounded at the old
    behaviour. Timed bookings only. Turn off to go back to firing at our clock.
  EOT
  type        = bool
  default     = true
}

variable "walden_window_opens_offset_ms" {
  description = <<-EOT
    When the tee sheet actually opens, as milliseconds past the club's stated
    06:30:00. A claim about the club, and the one being tested.

    Every refusal on record arrived under +1000ms (-60, -14, -7, 0, 0, 812, 817)
    and every grant over +1200ms (1239, 1240, 1291). On 2026-08-15 the refusal
    carried a Date header stamped inside the 06:30:00 second and the grant one
    inside 06:30:01, and the clock probe agreed with the application server to
    within that header's one-second resolution. The club is not running on a
    clock we misread: it refuses while its own clock still reads 06:30:00.

    Everything is timed from here - walden_reserve_sweep_offsets_ms are offsets
    past this instant, not past 06:30:00. Reporting deliberately is not: the race
    ledger still measures from the stated window, so a morning's numbers stay
    comparable with the ten data points above.

    This is the measured gate the opening burst is centred on (aim = this +
    walden_reserve_aim_margin_ms). Since 2026-09-25 every race brackets where
    the gate actually opened - the GATE_BRACKET log line, and
    `scripts/fetch_debug_artifacts.py gate` across mornings and weekdays - so
    when the brackets settle somewhere else, move this default to them.

    0 restores the historical behaviour of treating 06:30:00 as the open.
  EOT
  type        = number
  default     = 1000

  validation {
    condition     = var.walden_window_opens_offset_ms == floor(var.walden_window_opens_offset_ms) && var.walden_window_opens_offset_ms >= 0 && var.walden_window_opens_offset_ms <= 10000
    error_message = "walden_window_opens_offset_ms must be a whole number of milliseconds between 0 and 10000."
  }
}

variable "walden_reserve_aim_margin_ms" {
  description = <<-EOT
    How far past the gate (walden_window_opens_offset_ms) to aim, so the aim is
    gate + margin: +1005 with the defaults.

    Kept separate from walden_window_opens_offset_ms because the two are tuned
    for different reasons: that one is what we believe about the club, this one
    only puts the aim just after it. The probe's error is covered by the burst's
    dense part (walden_burst_dense_half_width_ms), not by this margin.

    5 since 2026-09-25. It was 30 here even after app/config.py moved to 0 on
    2026-09-04, and this default is what deploys - so every race in between aimed
    at +1030. Keep it equal to the default in app/config.py.
  EOT
  type        = number
  default     = 5

  validation {
    condition     = var.walden_reserve_aim_margin_ms == floor(var.walden_reserve_aim_margin_ms) && var.walden_reserve_aim_margin_ms >= 0 && var.walden_reserve_aim_margin_ms <= 1000
    error_message = "walden_reserve_aim_margin_ms must be a whole number of milliseconds between 0 and 1000."
  }
}

# The opening burst's shape, in milliseconds around the aim. See
# burst_plan_offsets_ms() in app/config.py, which turns these five numbers into
# the member list, and operations/design-gate-burst.md for why.
#
# With the defaults and a +1005 aim, in ms past 06:30:00:
#
#   705, 755, ... 1055      every 50ms   8 members
#
# 8 members, since 2.2.0 (28 every 10ms from +745 to +1015 before that).
# Every one asks for the target; the serial fallback walk runs after the burst.
# The whole plan moves with walden_window_opens_offset_ms, so once the gate is
# measured, moving that default re-centres the burst on it. Keep every
# default equal to its counterpart in app/config.py.

variable "walden_burst_start_before_aim_ms" {
  description = "How far before the aim the burst's first member is due: 300 puts it at +705 against a +1005 aim, 41ms under the earliest grant on record (+746). The span below the aim is where the gate is searched for."
  type        = number
  default     = 300

  validation {
    condition     = var.walden_burst_start_before_aim_ms == floor(var.walden_burst_start_before_aim_ms) && var.walden_burst_start_before_aim_ms >= 0 && var.walden_burst_start_before_aim_ms <= 1000
    error_message = "walden_burst_start_before_aim_ms must be a whole number of milliseconds between 0 and 1000."
  }
}

variable "walden_burst_end_after_aim_ms" {
  description = "How far after the aim the burst may reach: 50 allows members up to +1055 against a +1005 aim, so a gate at the nominal +1000 to +1010 still has a member after it."
  type        = number
  default     = 50

  validation {
    condition     = var.walden_burst_end_after_aim_ms == floor(var.walden_burst_end_after_aim_ms) && var.walden_burst_end_after_aim_ms >= 0 && var.walden_burst_end_after_aim_ms <= 3000
    error_message = "walden_burst_end_after_aim_ms must be a whole number of milliseconds between 0 and 3000."
  }
}

variable "walden_burst_dense_half_width_ms" {
  description = "Half-width of the burst's dense part around the aim: 300 makes the dense part as wide as the whole span (+705 to +1055 against a +1005 aim, clipped by the end above), so the burst is one even grid. Wherever the gate falls inside it, some member arrives within one dense spacing after it."
  type        = number
  default     = 300

  validation {
    condition     = var.walden_burst_dense_half_width_ms == floor(var.walden_burst_dense_half_width_ms) && var.walden_burst_dense_half_width_ms >= 0 && var.walden_burst_dense_half_width_ms <= 500
    error_message = "walden_burst_dense_half_width_ms must be a whole number of milliseconds between 0 and 500."
  }
}

variable "walden_burst_dense_spacing_ms" {
  description = "Spacing of the burst's dense part, and so how far after the gate its first member can land at worst. 50 keeps the burst to 8 members, so the club is not queued by our own asks and their answers can be read in order; 10ms brackets under a 28-member burst moved with the burst's start."
  type        = number
  default     = 50

  validation {
    condition     = var.walden_burst_dense_spacing_ms == floor(var.walden_burst_dense_spacing_ms) && var.walden_burst_dense_spacing_ms >= 1 && var.walden_burst_dense_spacing_ms <= 100
    error_message = "walden_burst_dense_spacing_ms must be a whole number of milliseconds between 1 and 100."
  }
}

variable "walden_burst_sparse_spacing_ms" {
  description = "Spacing of the burst outside its dense part, stepped outward from the dense part's edges. Unused while the dense part spans the whole burst."
  type        = number
  default     = 20

  validation {
    condition     = var.walden_burst_sparse_spacing_ms == floor(var.walden_burst_sparse_spacing_ms) && var.walden_burst_sparse_spacing_ms >= 1 && var.walden_burst_sparse_spacing_ms <= 500
    error_message = "walden_burst_sparse_spacing_ms must be a whole number of milliseconds between 1 and 500."
  }
}

variable "walden_burst_prewarm_connections" {
  description = <<-EOT
    Open one connection per burst member ~2s before the burst, so no member pays
    a TCP and TLS handshake at its own instant.

    Until 2026-09-25 every member dialled at fire time - httpx drops a pooled
    connection after 5s idle and staging ends 66-95s before the window - so each
    ask reached the wire ~55ms after its logged send. The one morning the first
    ask rode a still-open connection (2026-09-18, staging ran late) is the only
    burst-era Friday that won 08:38. false restores dialling at fire time.
  EOT
  type        = bool
  default     = true
}

variable "walden_reserve_sweep_offsets_ms" {
  description = <<-EOT
    Milliseconds past the open (walden_window_opens_offset_ms) to ask for the
    target slot at, comma-separated, before any fallback tee time is tried.

    These are retries, not a search. 0 is the aim point - the instant we believe
    the sheet opens - and the rest exist to catch that belief being wrong. A grant
    at 0 confirms it; a grant at 250 or 1000 says the boundary is later than the
    club's second tick and walden_window_opens_offset_ms should move.

    250 is fired without waiting for 0's answer (see
    walden_reserve_pipeline_opening_pair), which puts it near +1280ms measured
    from the stated window - close to the +1239/1240/1291 that have actually been
    granted. So a wrong hypothesis costs a rung rather than the morning.

    1000 is the last ask before the fallback list, landing near +2030ms from the
    stated window, past every grant on record.

    Spacing is bounded by how fast the club answers, not by what is set here: a
    rung is reached only once the previous answer lands, and a Reserve round trip
    has measured 593-828ms. A rung our own latency has just overshot still fires
    (see _RUNG_LATE_GRACE_MS in walden_http_booker.py), but one spaced tighter
    than a round trip will not fire at the instant it names.

    "0" restores the historical single ask.
  EOT
  type        = string
  default     = "0,250,1000"

  validation {
    # Whitespace is tolerated because the parser in app/config.py strips it, and
    # a plan that rejected "0, 150" while the service accepted it would be a
    # surprise in the wrong direction. Negative offsets are refused here rather
    # than silently dropped at boot: arriving before the window is the one thing
    # every saved morning says does not work, so asking for it is a mistake
    # worth surfacing at plan time.
    condition     = can(regex("^[0-9]+( *, *[0-9]+)*$", var.walden_reserve_sweep_offsets_ms))
    error_message = "Must be non-negative whole milliseconds, comma-separated, e.g. \"0,150,300\"."
  }
}

variable "walden_reserve_pipeline_opening_pair" {
  description = <<-EOT
    Fire the first two sweep offsets without waiting for the first one's answer.

    Serialised, the ladder cannot ask twice inside one round trip. On 2026-08-15
    the first Reserve went at -60ms, its refusal landed at +940ms, and by then
    the +900 rung was gone - so the next question could not go until +1240ms.
    That is harmless when the first rung is 0 and expected to fail, but the first
    rung now aims at the club's second tick, and aiming there serially would push
    the follow-up to ~+1780ms, later than the +1240ms that has been granted three
    times.

    Pipelined, the pair brackets the open inside one round trip. Both requests
    are for the same slot, so neither can reserve a second tee time and collide
    with the club's one-round-per-day rule; the worst case is the club granting
    the same hold twice.

    Off by default, and not because it is thought wrong. Serially the ladder now
    asks at roughly +1030, +1770 and +2510ms from the stated window - all past
    every refusal on record, the last two past every grant - so this buys an ask
    at +1280 instead of +1770, which only pays when the hypothesis is wrong and
    the slot is contested.

    Against that it is untested against the club, and the sequence it creates - a
    Reserve granted while a second for the same slot is already in flight - has
    never been observed. With rung 0 now being the hypothesis rather than a
    guess, a right hypothesis makes that sequence the daily case, not the rare
    one. Exercise it with an ad-hoc booking before letting it near the race.

    Needs at least two offsets and a timed booking; ignored otherwise.
  EOT
  type        = bool
  default     = false
}

variable "walden_capture_race_ledger" {
  description = <<-EOT
    Write the per-attempt race ledger to the debug artifacts bucket.

    Only the final Reserve response was ever kept, and on both mornings the club
    actually granted a slot the evidence sat in an earlier one. This stores every
    attempt's raw partial-response, including the <eval> scripts and callback
    parameters the parser used to discard - the place a dialog the club *showed*
    is expected to differ from one it merely re-rendered.

    On. It writes only on the race path and only to the debug bucket.
  EOT
  type        = bool
  default     = true
}

variable "walden_fast_booking_batch" {
  description = <<-EOT
    Whether the scheduled 6:30 batch runs the fast chain (JS, or direct HTTP
    when the flag above is on) instead of the original Selenium flow. This is
    what the fast chain was built for, so it defaults on.

    Turning it off is a genuine kill switch, not just a speed change: the batch
    falls back to a Python-side precision wait for the booking window, because
    the 6:30 gate itself lives inside the fast chain.
  EOT
  type        = bool
  default     = true
}

variable "debug_artifacts_bucket" {
  description = "GCS bucket name for debug artifacts (screenshots + HTML)"
  type        = string
  default     = "gen-lang-client-0822973627-teetime-debug-artifacts"
}

###############################################################################
# The observer job (issue #189). See terraform/observer.tf.
###############################################################################

variable "observer_enabled" {
  description = <<-EOT
    Whether the read-only tee sheet observer runs each morning.

    On by default, and on deliberately: this job exists because two
    incompatible explanations for four lost Fridays - a late gate, or a faster
    rival - both fit every artifact the racer can produce, and they call for
    opposite fixes. Only an independent reader of the sheet during the window
    separates them. A flag defaulted off is a flag that never runs, which is
    how WALDEN_DIRECT_HTTP_BOOKING sat dead in production for months.

    Turning this off destroys the Cloud Scheduler entry but keeps the job, so
    it can still be executed by hand for a dry run.

    The observer never sends a Reserve, so it cannot cost a booking. The one
    way it could interfere is session contention on the shared credential, and
    the 06:26/06:28 ordering makes the observer the casualty of that rather
    than the race.
  EOT
  type        = bool
  default     = true
}

variable "observer_schedule" {
  description = <<-EOT
    Cron schedule for the observer, in var.timezone.

    06:24, four minutes ahead of the racer's 06:28. Do not move this to or past
    06:28: the earlier login is what guarantees that any future single-session
    enforcement by the club would drop the observer rather than the booking.

    Why 06:24 rather than 06:26, which is the time issue #189 names: the issue
    requires the observer to be *logged in and date-selected by* 06:26, and this
    is when the job STARTS. A cold start has to pull the image, boot Python,
    launch Chrome, log in, load the tee sheet and park on the date - normally
    well under a minute, but a slow one at 06:26 would still be preparing when
    the racer logs in at 06:28, which inverts the ordering the whole fail-safe
    rests on. Four minutes of margin costs nothing but idle time.
    _report_readiness logs an ERROR if preparation still lands late, so a
    recurring squeeze is visible rather than silent.

    Every morning, not just Fridays. Non-Fridays are a control group showing
    what an uncontested gate looks like, and they come free.
  EOT
  type        = string
  default     = "24 6 * * *"
}

variable "observer_phone_number" {
  description = <<-EOT
    Whose due booking tells the observer which date to watch.

    Empty falls back to the earliest booking due that morning. Phase 0 is scoped to a single booking job - the founding
    member's - so this is normally left empty.

    When the chosen requester has nothing due, the observer still watches
    today + DAYS_IN_ADVANCE, which is the sheet that opens at the window
    regardless of whether anyone asked for a tee time on it.
  EOT
  type        = string
  default     = ""
}

variable "observer_snapshot_count" {
  description = <<-EOT
    How many snapshots to take, one per interval from the window.

    Nine, giving +0s through +8s. The window is decided inside about three
    seconds and the first grant to anyone has never been observed later than
    club :06, so eight seconds covers the contested span with room either side.
  EOT
  type        = number
  default     = 9

  # Both this and the interval below fail silently when non-positive: a count of
  # zero captures nothing, and a non-positive interval collapses every snapshot
  # onto the window instant while the run still reports itself fine. Rejected
  # here as well as in Settings, so a bad tfvars never reaches the container.
  validation {
    condition     = var.observer_snapshot_count >= 1 && floor(var.observer_snapshot_count) == var.observer_snapshot_count
    error_message = "observer_snapshot_count must be a whole number of at least 1; a non-positive count captures no snapshots at all."
  }
}

variable "observer_snapshot_interval_ms" {
  description = "Milliseconds between snapshots. A day-tab re-render costs ~730ms, so 1000 holds cadence."
  type        = number
  default     = 1000

  validation {
    condition     = var.observer_snapshot_interval_ms >= 1 && floor(var.observer_snapshot_interval_ms) == var.observer_snapshot_interval_ms
    error_message = "observer_snapshot_interval_ms must be a whole number of at least 1; a non-positive interval fires every snapshot at the window instant, recording one moment instead of nine."
  }
}

variable "observer_snapshot_start_offset_ms" {
  description = <<-EOT
    Milliseconds to shift every planned snapshot tick, relative to the window.

    Negative by default: -500 puts the first snapshot half a second before the
    window as a control, and moves the first post-window snapshot to +500ms
    instead of +0ms, so a slot already gone at +0.5s can be compared against
    the same slot's own -0.5s reading rather than only against another
    morning's. May be negative or zero, unlike count and interval - but a
    fractional value (e.g. -500.5) is its own silent-failure mode: Terraform's
    `number` type accepts it, `tostring()` passes it straight through as the
    env var, and only then does Settings' `int` field reject it, crashing the
    observer job at startup instead of at `terraform plan`.
  EOT
  type        = number
  default     = -500

  validation {
    condition     = floor(var.observer_snapshot_start_offset_ms) == var.observer_snapshot_start_offset_ms
    error_message = "observer_snapshot_start_offset_ms must be a whole number; a fractional value passes terraform but is rejected by Settings at container startup."
  }
}

variable "observer_horizon_days" {
  description = <<-EOT
    How many dates past the watched one the observer reads after the window,
    recording each one's slot grid for the booking conversation (issue #216).

    Seven reads D+8 through D+14, so every date is read on each of the seven
    mornings before its own race. Zero turns the read off.

    After the window only, and after that morning's snapshots are stored: each
    date is a calendar round trip of about four seconds, and none of it may
    land where the evidence is taken.

    Whether the club renders rows for a date more than seven days out is
    untested. The first morning this runs answers it - each date logs its
    Northgate row count, and horizon.json beside the snapshots records it.
  EOT
  type        = number
  default     = 7

  validation {
    condition     = var.observer_horizon_days >= 0 && var.observer_horizon_days <= 30 && floor(var.observer_horizon_days) == var.observer_horizon_days
    error_message = "observer_horizon_days must be a whole number from 0 to 30; each date costs a calendar round trip, and Settings rejects anything outside that range at container startup."
  }
}

variable "observer_cpu" {
  description = "CPU for the observer job. Its own container, so it contends with nothing that races."
  type        = string
  default     = "1"
}

variable "observer_memory" {
  description = <<-EOT
    Memory for the observer job.

    Headless Chrome peaks around 1 GiB with a 150-slot tee sheet loaded, and
    the observer additionally holds all nine snapshots in memory until the
    window has passed (~6MB, uploaded afterwards so no network round trip sits
    between two snapshots). 2Gi for the same reason the service uses 2Gi: at
    1Gi the container was OOM-killed mid-booking on 2026-08-02.
  EOT
  type        = string
  default     = "2Gi"

  # Same guard, same reasoning, and the same single-try() shape as
  # cloud_run_memory: the default only applies when a caller omits the variable,
  # so an override could still set 1Gi and reintroduce the OOM - here it would
  # kill Chrome mid-window and lose the morning's evidence. Written as one try()
  # because Terraform does not guarantee short-circuit evaluation of &&, so a
  # malformed value must fall through to false rather than erroring out of the
  # check. Avoids endswith(), which needs Terraform 1.3 (this module allows 1.0).
  validation {
    condition = try(
      tonumber(regex("^([0-9]+)(Mi|Gi)$", var.observer_memory)[0]) *
      (regex("^([0-9]+)(Mi|Gi)$", var.observer_memory)[1] == "Gi" ? 1024 : 1) >= 2048,
      false
    )
    error_message = "observer_memory must be at least 2Gi (or 2048Mi), formatted like \"2Gi\" or \"2048Mi\". The observer runs the same headless Chrome that was OOM-killed at 1Gi, and additionally holds all nine snapshots in memory until the window has passed."
  }
}

variable "login_check_enabled" {
  description = <<-EOT
    Whether the evening login check (terraform/login_check.tf) signs in to
    Walden each day. Off destroys the Cloud Scheduler entry and keeps the job,
    which can still be run by hand. While it is off, the 18:00 early warning
    tells the admin each evening before a race that the login is untested.
  EOT
  type        = bool
  default     = true
}

variable "login_check_schedule" {
  description = <<-EOT
    Cron schedule for the evening login check, in var.timezone.

    17:45: before the 18:00 early warning that reads its result, and twelve
    hours from the race. Keep it before 18:00 and well away from 06:15-06:45,
    where a sign-in on the same member's login could share the morning with
    the observer's and the racer's.
  EOT
  type        = string
  default     = "45 17 * * *"
}

variable "racer_fanout_enabled" {
  description = <<-EOT
    Race the 6:30 AM window as the racer job (terraform/racer.tf), one task per
    requester in its own container, instead of through the booking service's
    /jobs/execute-due-bookings endpoint (issue #184).

    On. The service raced every requester one after another in one process, so
    on 2026-09-13 the second requester's Reserves went out about 74 seconds
    into the window. Running them concurrently in that one process instead would
    put N headless Chromes on one vCPU inside the same three seconds.

    Turning this off destroys the racer's scheduler entry and restores the
    service's 06:28 entry - the rollback path. The job itself stays, so it can
    still be executed by hand.
  EOT
  type        = bool
  default     = true
}

variable "racer_schedule" {
  description = <<-EOT
    Cron schedule that starts the racer job, in var.timezone.

    06:25, three minutes earlier than the service's 06:28 entry. On 2026-09-13 the
    observer job was triggered at 06:24:00 and its Python process first logged at
    06:26:10, so a job started at 06:28 would reach the tee sheet after the
    window. Each task holds its login to 06:28 regardless (LOGIN_LEAD_S in
    app/racer/run.py), so starting earlier only buys margin for the cold start -
    and a task that is still late logs an ERROR saying to move this earlier.

    Do not move this before observer_schedule: a racer task logs in at 06:28 no
    matter when it starts, but the observer must still be the older session.
  EOT
  type        = string
  default     = "25 6 * * *"
}

variable "member_pseudonyms_reserved" {
  description = <<-EOT
    Member labels already assigned by hand in MEMBER_PSEUDONYM_REGISTRY
    (issue #256), comma-separated. The service gives each member who connects
    a login the next "Member <letter>" that is neither listed here nor already
    stored, so a self-onboarded member never collides with someone labelled
    by hand. Labels are what the public race reports use, so this is not
    secret. Add a label here if one is ever assigned by hand again.
  EOT
  type        = string
  default     = "Member A,Member B"
}

variable "racer_max_requesters" {
  description = <<-EOT
    How many racer tasks start each morning - a ceiling on the number of
    requesters whose races run concurrently, not a count of them.

    Each task claims one requester's due bookings for a date and exits in
    seconds if none are left, so spare tasks cost a few seconds of container
    each. On a morning with more requesters than this, the extra groups are
    raced late - after the window, by whichever task finishes its own race
    first - or reported to their members as not attempted, so keep it above
    the number of friends onboarded.
  EOT
  type        = number
  default     = 4

  # Ten is the ceiling operations/design-observer-and-fanout.md sets before rate
  # limiting and the club's terms need revisiting.
  validation {
    condition     = var.racer_max_requesters >= 1 && var.racer_max_requesters <= 10 && floor(var.racer_max_requesters) == var.racer_max_requesters
    error_message = "racer_max_requesters must be a whole number from 1 to 10. Past 10, revisit rate limiting and the club's terms first (operations/design-observer-and-fanout.md)."
  }
}

variable "racer_cpu" {
  description = <<-EOT
    CPU for each racer task. Each task is one browser in its own container, so
    nothing else from another booking contends for it - but its own Chrome does.

    2 since 2026-09-25. On about half the race mornings measured, Chrome (or
    something else in the container) used 100-490ms of CPU during the first
    answers, and burst members due after answers began arriving left up to 204ms
    late on one vCPU. The BURST_CPU and BURST_TIMING log lines, and run.json's
    burstCpu and burstWrites, say whether the second vCPU is earning its keep:
    run-queue delay and write drift near zero with 2, against a morning or two
    back on 1 with the same plan, is the comparison.
  EOT
  type        = string
  default     = "2"
}

variable "racer_memory" {
  description = <<-EOT
    Memory for each racer task.

    The same headless Chrome as the service, which was OOM-killed at 1Gi
    mid-booking on 2026-08-02 and lost the result notification.
  EOT
  type        = string
  default     = "2Gi"

  # Same single-try() guard as cloud_run_memory and observer_memory.
  validation {
    condition = try(
      tonumber(regex("^([0-9]+)(Mi|Gi)$", var.racer_memory)[0]) *
      (regex("^([0-9]+)(Mi|Gi)$", var.racer_memory)[1] == "Gi" ? 1024 : 1) >= 2048,
      false
    )
    error_message = "racer_memory must be at least 2Gi (or 2048Mi), formatted like \"2Gi\" or \"2048Mi\". Headless Chrome OOM-killed the container at 1Gi, losing the booking result."
  }
}

variable "debug_artifact_retention_days" {
  description = <<-EOT
    How long objects under walden/ in the debug-artifacts bucket are kept (issue
    #269, operations/retention.md). They are copies of the club's tee sheet and
    can show members' names, and a morning is diagnosed within days. operations/
    is not affected: no lifecycle rule matches it.

    Applying this deletes every walden/ object already older than the value.
  EOT
  type        = number
  default     = 90
}
