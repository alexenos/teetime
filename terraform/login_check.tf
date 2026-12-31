###############################################################################
# The evening login check (app/observer/login_check.py)
#
# A Cloud Run job that signs in to Walden once, at 17:45 CT, with the login of
# the member who races first the next morning, and records the outcome in
# login_checks. The 18:00 early warning (terraform/main.tf, early_warning) reads
# it and tells the admin when the sign-in failed or did not happen.
#
# Why: on 2026-12-31 the club's site served a Cloudflare challenge in place of
# the login form, and nothing noticed until the racer's 06:28 login
# (operations/race-reports/2026-12-31.md). The early warning itself uses no
# browser, by design, so it could not have seen it.
#
# Why a job of its own rather than the service or the observer:
#
#   * Not the service. The service has one instance and room for one Chrome
#     (CLAUDE.md); a browser there could collide with an ad-hoc booking.
#   * Not the observer's own job. That job's schedule and run are built around
#     the 06:30 window; this one opens no tee sheet and takes no snapshots.
#     Running it as the observer's job with an override would need the
#     scheduler to hold the run-with-overrides permission there too.
#
# It reuses the observer's service account: the same two Walden secrets, the
# credential store and the database, and no Telegram or Gemini credentials. It
# runs the observer package, which links no Reserve path (tests/test_observer.py).
#
# 17:45 is twelve hours from the 06:15-06:45 race period. One sign-in, no
# retries, a five-minute timeout.
###############################################################################

locals {
  login_check_job_name = "${local.service_name}-login-check"
}

resource "google_cloud_run_v2_job" "login_check" {
  name     = local.login_check_job_name
  location = var.region

  template {
    parallelism = 1
    task_count  = 1

    template {
      service_account = google_service_account.observer.email

      # One sign-in a day. A retry would be a second sign-in on the same member's
      # login for no new information; the early warning reports a missing result.
      max_retries = 0

      # A cold start, Chrome, one login page and a 15-second form wait take well
      # under a minute. The timeout only stops a hung browser holding an instance.
      timeout = "300s"

      containers {
        image = var.container_image != "" ? var.container_image : "${var.region}-docker.pkg.dev/${var.project_id}/${local.service_name}/${local.service_name}:latest"

        command = ["python", "-m", "app.observer.login_check"]

        resources {
          limits = {
            cpu    = var.observer_cpu
            memory = var.observer_memory
          }
        }

        # Which booking races next is read against the window.
        env {
          name  = "BOOKING_OPEN_HOUR"
          value = tostring(var.booking_open_hour)
        }

        env {
          name  = "BOOKING_OPEN_MINUTE"
          value = tostring(var.booking_open_minute)
        }

        # Where the page a challenged login stopped on is kept.
        env {
          name  = "DEBUG_ARTIFACTS_BUCKET"
          value = var.debug_artifacts_bucket
        }

        env {
          name  = "LOG_LEVEL"
          value = var.log_level
        }

        # With nothing due tomorrow, the watcher's login is the one checked.
        env {
          name  = "OBSERVER_PHONE_NUMBER"
          value = var.observer_phone_number
        }

        dynamic "env" {
          for_each = local.kms_env
          content {
            name  = env.key
            value = env.value
          }
        }

        dynamic "env" {
          for_each = toset(local.observer_secrets)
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
  }

  depends_on = [
    google_project_service.apis,
    google_secret_manager_secret_iam_member.observer_secret_access,
  ]
}

resource "google_cloud_run_v2_job_iam_member" "login_check_scheduler_invoker" {
  name     = google_cloud_run_v2_job.login_check.name
  location = google_cloud_run_v2_job.login_check.location
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.scheduler.email}"
}

resource "google_cloud_scheduler_job" "login_check" {
  count = var.login_check_enabled ? 1 : 0

  name        = "${local.service_name}-login-check"
  description = "Sign in to Walden once the evening before a race (read-only)"
  schedule    = var.login_check_schedule
  time_zone   = var.timezone

  attempt_deadline = "60s"

  # No retries, as for the observer: jobs:run returns once the execution is
  # created, so a retry after a lost acknowledgement would start a second one.
  # A start that never happened shows up at 18:00 as a day with no result.
  retry_config {
    retry_count = 0
  }

  http_target {
    http_method = "POST"
    uri         = "https://${var.region}-run.googleapis.com/apis/run.googleapis.com/v1/namespaces/${var.project_id}/jobs/${google_cloud_run_v2_job.login_check.name}:run"

    oauth_token {
      service_account_email = google_service_account.scheduler.email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }

  depends_on = [
    google_project_service.apis,
    google_cloud_run_v2_job_iam_member.login_check_scheduler_invoker,
  ]
}
