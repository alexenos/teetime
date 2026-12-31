terraform {
  required_version = ">= 1.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 5.0"
    }
  }

  backend "gcs" {
    bucket = "teetime-terraform-state"
    prefix = "terraform/state"
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  service_name = "teetime"
  # Derive the stable Cloud Run URL from known values (avoids self-reference)
  # Format: https://{service}-{project_number}.{region}.run.app
  cloud_run_url = "https://${local.service_name}-${data.google_project.project.number}.${var.region}.run.app"
  apis = [
    "run.googleapis.com",
    "cloudbuild.googleapis.com",
    "secretmanager.googleapis.com",
    "cloudscheduler.googleapis.com",
    "artifactregistry.googleapis.com",
    "iam.googleapis.com",
    "storage.googleapis.com",
    "cloudkms.googleapis.com",
    # The billing export's dataset (cost.tf). The Data Transfer API is needed
    # only for the pricing export, which the cost Routine does not read.
    "bigquery.googleapis.com",
    # The database being stood up beside Cloud SQL (firestore.tf, #168).
    "firestore.googleapis.com",
  ]
  discord_secrets = [
    "DISCORD_BOT_TOKEN",
    "DISCORD_USER_ID",
  ]

  telegram_secrets = [
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_ALLOWED_USER_IDS",
    "TELEGRAM_WEBHOOK_SECRET",
  ]

  # Gated the same way as the channel secrets below: CREDENTIAL_ENCRYPTION_KEY
  # (issue #179) is added incrementally as friends are onboarded, not at first
  # deploy, so it must not be an unconditional runtime dependency - a Cloud
  # Run revision referencing a secret with no version fails to deploy.
  credential_secrets = [
    "CREDENTIAL_ENCRYPTION_KEY",
  ]

  # Gated for the same reason, and deliberately NOT folded into
  # telegram_secrets: those already have versions and Telegram is live, so
  # adding an eighth unversioned secret to that list would fail the very next
  # deploy of a service that is working fine. Proxy booking (issue #185) is off
  # until the version exists and admin_proxy_enabled is flipped.
  admin_proxy_secrets = [
    "TELEGRAM_ADMIN_USER_ID",
  ]

  # The members group's chat ID (issue #239): anyone in that Telegram group may
  # use the bot, so letting a member in is approving their join request rather
  # than a new allowlist version and a redeploy. A secret rather than a
  # variables.tf default because the repository is public. Gated like the two
  # above, for the same reason: unversioned until the group exists.
  group_access_secrets = [
    "TELEGRAM_MEMBERS_CHAT_ID",
  ]

  # Every secret this project stores. Deliberately NOT scoped by
  # messaging_channel: dropping a secret from this list would have Terraform
  # delete it (and its versions) from Secret Manager, so flipping the channel
  # would destroy stored credentials. Channel scoping is applied to the
  # runtime env references and IAM grants below instead - that is where
  # least-privilege actually matters.
  #
  # The three TWILIO_* secrets and USER_PHONE_NUMBER were removed with Twilio
  # support (#178, #532). Removing them here deletes them, and every version,
  # on the apply after that merge; the build log's "Apply complete" line
  # records the destroys.
  secrets = concat([
    "GEMINI_API_KEY",
    "WALDEN_MEMBER_NUMBER",
    "WALDEN_PASSWORD",
    "SCHEDULER_API_KEY",
  ], local.discord_secrets, local.telegram_secrets, local.credential_secrets, local.admin_proxy_secrets, local.group_access_secrets)

  # Credentials for a channel (or optional feature) that is switched off.
  # Each is withheld independently of the others.
  disabled_channel_secrets = concat(
    var.messaging_channel == "discord" ? [] : local.discord_secrets,
    var.telegram_enabled ? [] : local.telegram_secrets,
    var.credential_store_enabled ? [] : local.credential_secrets,
    var.admin_proxy_enabled ? [] : local.admin_proxy_secrets,
    var.telegram_group_access_enabled ? [] : local.group_access_secrets,
  )

  # Secrets the running container may read. A channel's credentials are only
  # mounted (and only readable) while that channel is active.
  runtime_secrets = setsubtract(
    toset(local.secrets),
    toset(local.disabled_channel_secrets)
  )

  # Plain env shared by the booking service and the racer job (terraform/racer.tf),
  # so the booking path reads the same flags wherever it runs.
  #
  # WALDEN_DIRECT_HTTP_BOOKING landed in #123 but was never wired through, so the
  # deployed service could only ever run the code default - the direct path had
  # never actually executed in production. A flag added here reaches both.
  #
  # To change one of these for the deployed service, edit its default in
  # variables.tf. cloudbuild.yaml applies with only four -var flags and *.tfvars
  # is gitignored, so terraform.tfvars is not in the Cloud Build checkout and
  # every other variable resolves to its default.
  booking_env_base = {
    BOOKING_OPEN_HOUR                    = tostring(var.booking_open_hour)
    BOOKING_OPEN_MINUTE                  = tostring(var.booking_open_minute)
    DAYS_IN_ADVANCE                      = tostring(var.days_in_advance)
    LOG_LEVEL                            = var.log_level
    MESSAGING_CHANNEL                    = var.messaging_channel
    DEBUG_ARTIFACTS_BUCKET               = var.debug_artifacts_bucket
    WALDEN_DIRECT_HTTP_BOOKING           = tostring(var.walden_direct_http_booking)
    WALDEN_REFRESH_VIEW_AT_WINDOW        = tostring(var.walden_refresh_view_at_window)
    WALDEN_MEASURE_CLOCK_SKEW            = tostring(var.walden_measure_clock_skew)
    WALDEN_WINDOW_OPENS_OFFSET_MS        = tostring(var.walden_window_opens_offset_ms)
    WALDEN_RESERVE_AIM_MARGIN_MS         = tostring(var.walden_reserve_aim_margin_ms)
    WALDEN_BURST_START_BEFORE_AIM_MS     = tostring(var.walden_burst_start_before_aim_ms)
    WALDEN_BURST_END_AFTER_AIM_MS        = tostring(var.walden_burst_end_after_aim_ms)
    WALDEN_BURST_DENSE_HALF_WIDTH_MS     = tostring(var.walden_burst_dense_half_width_ms)
    WALDEN_BURST_DENSE_SPACING_MS        = tostring(var.walden_burst_dense_spacing_ms)
    WALDEN_BURST_SPARSE_SPACING_MS       = tostring(var.walden_burst_sparse_spacing_ms)
    WALDEN_BURST_PREWARM_CONNECTIONS     = tostring(var.walden_burst_prewarm_connections)
    WALDEN_RESERVE_SWEEP_OFFSETS_MS      = var.walden_reserve_sweep_offsets_ms
    WALDEN_RESERVE_PIPELINE_OPENING_PAIR = tostring(var.walden_reserve_pipeline_opening_pair)
    WALDEN_CAPTURE_RACE_LEDGER           = tostring(var.walden_capture_race_ledger)
    WALDEN_FAST_BOOKING_BATCH            = tostring(var.walden_fast_booking_batch)
    WALDEN_ADHOC_EXECUTE_DELAY_S         = tostring(var.walden_adhoc_execute_delay_s)
    WALDEN_ADHOC_UNTIMED_RETRY           = tostring(var.walden_adhoc_untimed_retry)
    RACER_MAX_REQUESTERS                 = tostring(var.racer_max_requesters)
    MEMBER_PSEUDONYMS_RESERVED           = var.member_pseudonyms_reserved
  }

  # Tells the app which KMS key encrypts member logins (issue #242, terraform/
  # kms.tf). Absent until credential_kms_enabled: new logins are then written
  # with the legacy Fernet key, exactly as before.
  kms_env = var.credential_kms_enabled ? {
    CREDENTIAL_KMS_KEY = google_kms_crypto_key.walden_logins.id
  } : {}

  booking_env = merge(local.booking_env_base, local.kms_env)
}

# The Discord secrets were created (with versions) via gcloud before this
# config landed, so the Cloud Run revision could reference them on its first
# deploy. These blocks adopt them into state; Terraform ignores an import
# block whose target is already in state, so they are no-ops afterwards and
# can be deleted once this has applied successfully.
import {
  to = google_secret_manager_secret.secrets["DISCORD_BOT_TOKEN"]
  id = "projects/${var.project_id}/secrets/DISCORD_BOT_TOKEN"
}

import {
  to = google_secret_manager_secret.secrets["DISCORD_USER_ID"]
  id = "projects/${var.project_id}/secrets/DISCORD_USER_ID"
}

data "google_project" "project" {
  project_id = var.project_id
}

resource "google_project_service" "apis" {
  for_each = toset(local.apis)

  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

resource "google_artifact_registry_repository" "teetime" {
  location      = var.region
  repository_id = local.service_name
  description   = "Docker repository for TeeTime application"
  format        = "DOCKER"

  # Every deploy pushes a ~1GB Chromium image tagged with its commit SHA, and
  # before this nothing deleted one. October 2026 billed USD 9.02 for this
  # repository's storage, rising through the month, against USD 9.54 for Cloud
  # SQL.
  #
  # KEEP outranks DELETE, so the net rule is: an image survives if it is one of
  # the ten newest, or younger than seven days. The newest is what the service
  # and both jobs run - the racer and observer pull it fresh every morning, so
  # it must never go - and the other nine are the rollback path.
  #
  # #425 applied this in dry run on 2026-11-11. Once #431 turned on DATA_WRITE
  # audit logs, the dry-run BatchDeleteVersions entries were checked against
  # the image list before #427 set this to false; the result is in #427's body.
  cleanup_policy_dry_run = false

  cleanup_policies {
    id     = "keep-recent-versions"
    action = "KEEP"
    most_recent_versions {
      keep_count = 10
    }
  }

  cleanup_policies {
    id     = "delete-older-than-7d"
    action = "DELETE"
    condition {
      tag_state  = "ANY"
      older_than = "604800s"
    }
  }

  depends_on = [google_project_service.apis]
}

# Record Artifact Registry writes, so the cleanup policy's runs are visible.
# Deleting versions, dry run included, is a DATA_WRITE operation, which Cloud
# Audit Logs does not keep unless asked: on 2026-11-12, a day after #425
# applied the policy, Logging held no BatchDeleteVersions entry of any kind.
# DATA_READ is left off on purpose - it would log every image pull by the
# service, racer and observer.
resource "google_project_iam_audit_config" "artifact_registry" {
  project = var.project_id
  service = "artifactregistry.googleapis.com"

  audit_log_config {
    log_type = "DATA_WRITE"
  }
}

resource "google_secret_manager_secret" "secrets" {
  for_each = toset(local.secrets)

  secret_id = each.value

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

resource "google_service_account" "cloud_run" {
  account_id   = "${local.service_name}-run"
  display_name = "TeeTime Cloud Run Service Account"
}

resource "google_secret_manager_secret_iam_member" "cloud_run_secret_access" {
  for_each = toset(local.runtime_secrets)

  secret_id = google_secret_manager_secret.secrets[each.value].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.cloud_run.email}"
}

resource "google_cloud_run_v2_service" "teetime" {
  name     = local.service_name
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  # Variable validation blocks cannot reference other variables on the
  # Terraform version Cloud Build pins (1.6), so the cross-variable invariant
  # is enforced here instead.
  lifecycle {
    precondition {
      condition = (
        var.messaging_channel != "discord" ||
        (var.cloud_run_min_instances == 1 && var.cloud_run_max_instances == 1)
      )
      error_message = join(" ", [
        "messaging_channel=\"discord\" requires cloud_run_min_instances and",
        "cloud_run_max_instances to both be exactly 1: the gateway holds a",
        "persistent WebSocket, so 0 instances drops the connection and >1",
        "opens a second session that double-processes every message.",
        "Got min=${var.cloud_run_min_instances}, max=${var.cloud_run_max_instances}.",
      ])
    }

    precondition {
      condition = !var.admin_proxy_enabled || var.credential_store_enabled
      error_message = join(" ", [
        "admin_proxy_enabled=true requires credential_store_enabled=true.",
        "Proxy booking resolves its target from the per-friend credential",
        "store and then books under that friend's login, so without",
        "CREDENTIAL_ENCRYPTION_KEY mounted every proxy booking fails when it",
        "tries to decrypt one - and it fails at 06:30, days after the booking",
        "was accepted, because nothing decrypts until the attempt runs.",
        "There is deliberately no shared-account fallback on this path.",
      ])
    }

    precondition {
      condition = !var.telegram_group_access_enabled || var.telegram_enabled
      error_message = join(" ", [
        "telegram_group_access_enabled=true requires telegram_enabled=true.",
        "Group membership is read from Telegram with the bot's token, and",
        "joins and leaves arrive on its webhook; neither exists with the",
        "Telegram channel off.",
      ])
    }
  }

  template {
    service_account = google_service_account.cloud_run.email

    scaling {
      min_instance_count = var.cloud_run_min_instances
      max_instance_count = var.cloud_run_max_instances
    }

    containers {
      image = var.container_image != "" ? var.container_image : "${var.region}-docker.pkg.dev/${var.project_id}/${local.service_name}/${local.service_name}:latest"

      resources {
        limits = {
          cpu    = var.cloud_run_cpu
          memory = var.cloud_run_memory
        }
        # CPU stays allocated for the instance's whole life, not only during
        # requests. Two things run outside any HTTP request: the Discord
        # gateway's WebSocket, and an ad-hoc booking, which the Telegram webhook
        # starts as a background task after it has already answered 200. With
        # cpu_idle = true both are CPU-throttled; on 2026-12-13 a throttled
        # ad-hoc booking's Chrome never started (DevToolsActivePort file doesn't
        # exist). While cloud_run_min_instances is 0 an idle service still scales
        # to zero, so the cost is only the minutes an instance stays up; at 1
        # (required for Discord) it is billed around the clock.
        cpu_idle = false
      }

      # Shared with the racer job - see local.booking_env.
      dynamic "env" {
        for_each = local.booking_env
        content {
          name  = env.key
          value = env.value
        }
      }

      # The racer job an ad-hoc booking is started in (issue #557,
      # app/services/racer_launcher.py). Built from its parts rather than read
      # from google_cloud_run_v2_job.racer, so the service does not depend on
      # the job resource. The permission to start it is racer_adhoc_launcher in
      # racer.tf.
      env {
        name  = "RACER_JOB"
        value = "projects/${var.project_id}/locations/${var.region}/jobs/${local.racer_job_name}"
      }

      env {
        name  = "SCHEDULER_SERVICE_ACCOUNT"
        value = google_service_account.scheduler.email
      }

      env {
        name  = "OIDC_AUDIENCE"
        value = local.cloud_run_url
      }

      # Where Telegram registers its webhook at startup. Not a secret - it is
      # the service's own public URL, the same one Cloud Scheduler is pointed
      # at. Empty when Telegram is off, which skips registration.
      env {
        name  = "TELEGRAM_WEBHOOK_BASE_URL"
        value = var.telegram_enabled ? local.cloud_run_url : ""
      }

      dynamic "env" {
        for_each = toset(local.runtime_secrets)
        content {
          name = env.value
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.secrets[env.value].secret_id
              version = "latest"
            }
          }
        }
      }

      dynamic "env" {
        for_each = var.enable_cloud_sql ? [1] : []
        content {
          name  = "DATABASE_URL"
          value = "postgresql+asyncpg://${google_sql_user.teetime[0].name}:${random_password.db_password[0].result}@/${google_sql_database.teetime[0].name}?host=/cloudsql/${google_sql_database_instance.teetime[0].connection_name}"
        }
      }

      dynamic "volume_mounts" {
        for_each = var.enable_cloud_sql ? [1] : []
        content {
          name       = "cloudsql"
          mount_path = "/cloudsql"
        }
      }
    }

    dynamic "volumes" {
      for_each = var.enable_cloud_sql ? [1] : []
      content {
        name = "cloudsql"
        cloud_sql_instance {
          instances = [google_sql_database_instance.teetime[0].connection_name]
        }
      }
    }
  }

  depends_on = [
    google_project_service.apis,
    google_secret_manager_secret_iam_member.cloud_run_secret_access,
  ]
}

# Debug artifacts bucket for Selenium screenshots/HTML (Cloud Run /tmp is ephemeral)
resource "google_storage_bucket" "debug_artifacts" {
  name                        = var.debug_artifacts_bucket
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

  # Prevent accidental deletion of debug evidence unless explicitly changed.
  force_destroy = false

  versioning {
    enabled = true
  }

  # Retention (issue #269, operations/retention.md). Scoped to walden/ - the
  # failure captures, race artifacts and observer snapshots, which hold copies
  # of the club's tee sheet and can show members' names. operations/ is the
  # Routines' append-only ledgers, which are measurements and are kept; no rule
  # here may match that prefix.
  #
  # The bucket is versioned, so the first rule only turns the live object into a
  # noncurrent version; the second is what removes it. The bucket's 7-day soft
  # delete then holds it a week longer, for an undo.
  lifecycle_rule {
    condition {
      age            = var.debug_artifact_retention_days
      with_state     = "LIVE"
      matches_prefix = ["walden/"]
    }
    action {
      type = "Delete"
    }
  }

  # Conditions in one rule are ANDed, rules are ORed. Without age here, a
  # version superseded by an overwrite on day 1 would go on day 8, not day 90;
  # without with_state, the rule above would also delete noncurrent versions on
  # age alone, skipping the 7-day wait.
  lifecycle_rule {
    condition {
      age                        = var.debug_artifact_retention_days
      days_since_noncurrent_time = 7
      with_state                 = "ARCHIVED"
      matches_prefix             = ["walden/"]
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.apis]
}

resource "google_storage_bucket_iam_member" "cloud_run_debug_artifacts_writer" {
  bucket = google_storage_bucket.debug_artifacts.name
  role   = "roles/storage.objectCreator"
  member = "serviceAccount:${google_service_account.cloud_run.email}"
}

# The Routine sessions run as teetime-artifact-reader, which holds
# roles/storage.objectViewer on this bucket and roles/logging.viewer on the
# project. Both were granted by hand - see operations/debug-artifact-access.md -
# so that account is deliberately not managed here; only this binding is.
#
# Read alone is not enough once a Routine has to record what it did. Without
# this, a session gets:
#
#   teetime-artifact-reader@... does not have storage.objects.create access
#   Permission 'storage.objects.create' denied on ... /objects/operations/...
#
# objectCreator, not objectAdmin, for the same reason observer.tf uses it: the
# grant lets a session add an object and gives it no way to overwrite or delete
# one. That is what keeps the race artifacts stored beside these ledgers safe
# from a session that goes wrong, and it is why the ledgers are one object per
# run rather than one appended file - see operations/ledger/README.md.
#
# The condition confines it to the operations/ prefix. Conditions on a bucket
# binding need uniform bucket-level access, which this bucket enables above.
resource "google_storage_bucket_iam_member" "routine_ledger_writer" {
  bucket = google_storage_bucket.debug_artifacts.name
  role   = "roles/storage.objectCreator"
  member = "serviceAccount:teetime-artifact-reader@${var.project_id}.iam.gserviceaccount.com"

  condition {
    title       = "operations_ledger_prefix_only"
    description = "Routine ledger rows only; no access to walden/ race artifacts."
    expression  = "resource.name.startsWith(\"projects/_/buckets/${var.debug_artifacts_bucket}/objects/operations/\")"
  }
}

resource "google_cloud_run_v2_service_iam_member" "public_access" {
  name     = google_cloud_run_v2_service.teetime.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

resource "google_service_account" "cloud_build" {
  account_id   = "${local.service_name}-build"
  display_name = "TeeTime Cloud Build Service Account"
}

resource "google_project_iam_member" "cloud_build_run_admin" {
  project = var.project_id
  role    = "roles/run.admin"
  member  = "serviceAccount:${google_service_account.cloud_build.email}"
}

resource "google_project_iam_member" "cloud_build_sa_user" {
  project = var.project_id
  role    = "roles/iam.serviceAccountUser"
  member  = "serviceAccount:${google_service_account.cloud_build.email}"
}

resource "google_project_iam_member" "cloud_build_logs_writer" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.cloud_build.email}"
}

resource "google_artifact_registry_repository_iam_member" "cloud_build_writer" {
  project    = var.project_id
  location   = var.region
  repository = google_artifact_registry_repository.teetime.name
  role       = "roles/artifactregistry.writer"
  member     = "serviceAccount:${google_service_account.cloud_build.email}"
}

# IAM permissions for Cloud Build to run Terraform
resource "google_storage_bucket_iam_member" "cloud_build_state_access" {
  bucket = "teetime-terraform-state"
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.cloud_build.email}"
}

resource "google_project_iam_member" "cloud_build_secret_admin" {
  project = var.project_id
  role    = "roles/secretmanager.admin"
  member  = "serviceAccount:${google_service_account.cloud_build.email}"
}

resource "google_project_iam_member" "cloud_build_cloudsql_admin" {
  project = var.project_id
  role    = "roles/cloudsql.admin"
  member  = "serviceAccount:${google_service_account.cloud_build.email}"
}

resource "google_project_iam_member" "cloud_build_scheduler_admin" {
  project = var.project_id
  role    = "roles/cloudscheduler.admin"
  member  = "serviceAccount:${google_service_account.cloud_build.email}"
}

resource "google_project_iam_member" "cloud_build_service_usage" {
  project = var.project_id
  role    = "roles/serviceusage.serviceUsageAdmin"
  member  = "serviceAccount:${google_service_account.cloud_build.email}"
}

# Cloud Build SA needs to be able to create/update the debug artifacts bucket via Terraform.
# Note: This is intentionally broad (project-level) to allow Terraform to create the bucket.
# Consider tightening after initial bootstrap by using bucket-level IAM once the bucket exists.
resource "google_project_iam_member" "cloud_build_storage_admin" {
  project = var.project_id
  role    = "roles/storage.admin"
  member  = "serviceAccount:${google_service_account.cloud_build.email}"
}

# Cloud Build trigger for auto-deploy on push to main
# Note: Requires GitHub connection to be set up first via Cloud Build console
resource "google_cloudbuild_trigger" "deploy_main" {
  name        = "${local.service_name}-deploy-main"
  description = "Deploy TeeTime to Cloud Run on push to main"
  location    = var.region

  github {
    owner = var.github_owner
    name  = var.github_repo
    push {
      branch = "^${var.github_branch}$"
    }
  }

  # A commit that touches only operations/ (race reports, runbooks) or docs/
  # (the published Pages site, including the scoreboard) has no effect on the
  # running service and should not pay for a rebuild + Cloud Run redeploy. The
  # same holds for .claude/ (session skills and launch.json), which neither the
  # image nor the build reads. CLAUDE.md sits at the root, not under .claude/,
  # so it is listed by name: it is session instructions, and the image carries
  # it only because the Dockerfile copies the whole tree. Nothing reads it.
  #
  # ignored_files only skips the trigger when EVERY changed file matches, so a
  # commit that also touches app code still fires normally. Every entry is
  # needed for the mixed case too: a commit touching operations/ and docs/ but
  # no code is skipped only because both patterns are listed.
  #
  # docs/ matters more than it looks. The scoreboard Routine
  # (operations/routines/scoreboard.md) publishes docs/scoreboard.json on every
  # run where a metric moved. Without this entry each of those publishes would
  # rebuild the image and redeploy the live booking service - daily, for a file
  # the service never reads.
  # tests/ and scripts/ are skipped for the same reason: the image carries them
  # only because the Dockerfile copies the whole tree. The service, racer and
  # observer run `app.*` entry points and nothing reads either directory; tests
  # are checked by the GitHub Actions `Tests` check, not by this build. If app/
  # ever imports from scripts/ (today a few docstrings only mention it), or a job
  # runs a script, remove scripts/** here or that change will not deploy.
  # .github/ (the Tests workflow and dependabot.yml) is skipped for the same
  # reason (#454): GitHub Actions reads it, and nothing in the image does.
  # Without it every Dependabot Actions bump rebuilt, redeployed and ran
  # terraform apply. If the image or a job ever reads .github/, remove it here.
  ignored_files = ["operations/**", "docs/**", ".claude/**", "CLAUDE.md", "tests/**", "scripts/**", ".github/**"]

  filename        = "cloudbuild.yaml"
  service_account = google_service_account.cloud_build.id

  substitutions = {
    _REGION       = var.region
    _SERVICE_NAME = local.service_name
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.cloud_build_run_admin,
    google_project_iam_member.cloud_build_sa_user,
    google_project_iam_member.cloud_build_logs_writer,
    google_artifact_registry_repository_iam_member.cloud_build_writer,
  ]
}

resource "google_service_account" "scheduler" {
  account_id   = "${local.service_name}-scheduler"
  display_name = "TeeTime Cloud Scheduler Service Account"
}

resource "google_cloud_run_v2_service_iam_member" "scheduler_invoker" {
  name     = google_cloud_run_v2_service.teetime.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.scheduler.email}"
}

# Wakes a scaled-to-zero instance one minute ahead of the 6:28 AM race
# trigger (issue #201). With cloud_run_min_instances=0, the first request
# after an idle period pays a cold start - image already warm from the last
# deploy, but still a fresh Python process and FastAPI startup (DB init,
# provider setup) - and that cost must not land on the 6:28 job itself,
# which is already racing a clock measured in milliseconds.
#
# One minute, not eight: Cloud Run documents idle instances as kept warm for
# "up to 15 minutes" after their last request, and that "up to" is
# discretionary, not a floor - Cloud Run can reclaim an idle instance sooner
# if it wants the capacity back. A bigger gap between this ping and the 6:28
# job doesn't buy more safety, it just widens the window in which the
# instance this ping woke could be scaled back down before the request that
# actually needs it - defeating the point of pinging at all. One minute
# gives roughly 5x the margin a worst-case ~11s cold start needs, without
# leaving that window open any longer than it has to be.
#
# GET /health is public and does no work beyond confirming the process is
# up, so this ping cannot itself interfere with anything on the booking path.
#
# Only while the service races (racer_fanout_enabled = false). With the fan-out
# the race runs in racer job containers, which are created fresh for every
# execution and cannot be warmed ahead of time - their cold start is absorbed by
# the racer's earlier trigger and its hold to the 06:28 login instead - and
# nothing on the race path touches this service, so waking it buys nothing.
resource "google_cloud_scheduler_job" "warmup" {
  count = var.racer_fanout_enabled ? 0 : 1

  name        = "${local.service_name}-warmup"
  description = "Wake a scaled-to-zero instance one minute ahead of the 6:28 AM booking run (issue #201)"
  schedule    = "27 6 * * *"
  time_zone   = var.timezone

  attempt_deadline = "30s"

  http_target {
    http_method = "GET"
    uri         = "${local.cloud_run_url}/health"
  }

  depends_on = [google_project_service.apis]
}

resource "google_cloud_scheduler_job" "execute_bookings" {
  # The in-service race, kept as the rollback path. With racer_fanout_enabled
  # the racer job's race_window entry (terraform/racer.tf) races instead, and
  # running both would race every booking twice.
  count = var.racer_fanout_enabled ? 0 : 1

  name        = "${local.service_name}-execute-bookings"
  description = "Execute due tee time bookings"
  # Run 2 minutes early (6:28 AM CT) to allow login before booking window opens at 6:30 AM
  # The job queries for bookings due at 6:30 AM and waits until that time to book
  schedule         = "28 6 * * *"
  time_zone        = var.timezone
  attempt_deadline = "300s"

  http_target {
    http_method = "POST"
    uri         = "${local.cloud_run_url}/jobs/execute-due-bookings"

    oidc_token {
      service_account_email = google_service_account.scheduler.email
      audience              = local.cloud_run_url
    }
  }

  depends_on = [google_project_service.apis]
}

# Deletes data past its retention period (issue #269). Three hours before the
# race, so it can never be holding a database lock when the racer claims its
# bookings. The periods are settings in app/config.py, not terraform variables:
# the endpoint is the only place they are read.
resource "google_cloud_scheduler_job" "purge_expired" {
  name             = "${local.service_name}-purge-expired"
  description      = "Delete data past its retention period (issue #269)"
  schedule         = "15 3 * * *"
  time_zone        = var.timezone
  attempt_deadline = "120s"

  # Deleting twice is harmless, so a retry after a lost acknowledgement is fine.
  retry_config {
    retry_count = 1
  }

  http_target {
    http_method = "POST"
    uri         = "${local.cloud_run_url}/jobs/purge-expired"

    oidc_token {
      service_account_email = google_service_account.scheduler.email
      audience              = local.cloud_run_url
    }
  }

  depends_on = [google_project_service.apis]
}

# Warns members about upcoming bookings that cannot succeed (issue #572). 18:00,
# after the workday: anything it finds - a closed day, and later a change on the
# club's site - leaves about twelve hours to fix or tell members before the next
# morning's 06:28 race. It runs long after the observer (06:25) has recorded the
# day's sheet grids, and it uses no browser, so it cannot contend with the racer.
# It also reads the 17:45 login check's result (terraform/login_check.tf) and
# tells the admin when the sign-in failed or did not happen.
resource "google_cloud_scheduler_job" "early_warning" {
  name             = "${local.service_name}-early-warning"
  description      = "Warn members about bookings that cannot succeed (issue #572)"
  schedule         = "0 18 * * *"
  time_zone        = var.timezone
  attempt_deadline = "120s"

  # A warning is recorded once delivered and never sent twice, so a retry
  # after a lost acknowledgement re-sends nothing.
  retry_config {
    retry_count = 1
  }

  http_target {
    http_method = "POST"
    uri         = "${local.cloud_run_url}/jobs/early-warning"

    oidc_token {
      service_account_email = google_service_account.scheduler.email
      audience              = local.cloud_run_url
    }
  }

  depends_on = [google_project_service.apis]
}

resource "random_password" "db_password" {
  count   = var.enable_cloud_sql ? 1 : 0
  length  = 32
  special = false
}

resource "google_sql_database_instance" "teetime" {
  count            = var.enable_cloud_sql ? 1 : 0
  name             = "${local.service_name}-db"
  database_version = "POSTGRES_15"
  region           = var.region

  settings {
    tier      = var.cloud_sql_tier
    disk_size = var.cloud_sql_disk_size
    disk_type = "PD_SSD"

    backup_configuration {
      enabled                        = true
      point_in_time_recovery_enabled = true
    }

    ip_configuration {
      ipv4_enabled = true
      require_ssl  = true
    }
  }

  deletion_protection = true

  depends_on = [google_project_service.apis]
}

resource "google_sql_database" "teetime" {
  count    = var.enable_cloud_sql ? 1 : 0
  name     = local.service_name
  instance = google_sql_database_instance.teetime[0].name
}

resource "google_sql_user" "teetime" {
  count    = var.enable_cloud_sql ? 1 : 0
  name     = local.service_name
  instance = google_sql_database_instance.teetime[0].name
  password = random_password.db_password[0].result
}

resource "google_project_iam_member" "cloud_run_sql_client" {
  count   = var.enable_cloud_sql ? 1 : 0
  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = "serviceAccount:${google_service_account.cloud_run.email}"
}
