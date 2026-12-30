# Firestore, stood up beside Cloud SQL for a parallel run (issue #168).
#
# Nothing reads or writes this database yet. The plan on #168 is four PRs:
#   1. this one: the database and who may use it
#   2. shadow writes: every write also goes here, Postgres stays the database
#      the bot reads, a failed Firestore write is only logged; a one-time copy
#      of existing rows and a nightly compare
#   3. shadow claim: each racer task also claims its group here at task start,
#      before the 06:28 hold, and logs whether the result matches Postgres
#   4. cutover: reads switch here by a setting, then Cloud SQL comes out
#
# Composite indexes are not defined here. They follow from the queries PR 2
# writes, and are added with them.

# The free tier applies to one database per project, and "(default)" is the one
# it has always covered, so the database takes that name. The project had no
# Firestore database before this one (`gcloud firestore databases list` returned
# none on 2026-12-30), so the create does not collide with an existing one.
resource "google_firestore_database" "teetime" {
  count = var.enable_firestore ? 1 : 0

  project     = var.project_id
  name        = "(default)"
  location_id = var.region
  type        = "FIRESTORE_NATIVE"

  # Stated rather than left to the default: the racer's claim will rely on a
  # transaction that locks what it reads, so two tasks cannot both take one
  # member's group. PESSIMISTIC is the default for new Native databases today.
  concurrency_mode            = "PESSIMISTIC"
  app_engine_integration_mode = "DISABLED"

  # Point-in-time recovery bills storage on top of the free tier. Backups are
  # decided at cutover, while Cloud SQL's own backups still cover the data.
  point_in_time_recovery_enablement = "POINT_IN_TIME_RECOVERY_DISABLED"

  # Terraform must not delete the data. ABANDON alone would let a destroy
  # succeed by dropping the database from state while it stays in the project,
  # and the next create would then fail on the existing name, so prevent_destroy
  # below makes the plan fail instead. Turning enable_firestore off therefore
  # needs a deliberate edit here, as deletion_protection does on Cloud SQL.
  delete_protection_state = "DELETE_PROTECTION_ENABLED"
  deletion_policy         = "ABANDON"

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [
    google_project_service.apis,
    google_project_iam_member.cloud_build_datastore_owner,
  ]
}

# Cloud Build runs terraform, so it creates the database and, in PR 2, its
# indexes. Not verified: IAM can take a few minutes to propagate, so the first
# apply after this merges may fail creating the database. Re-running the build
# applies it.
resource "google_project_iam_member" "cloud_build_datastore_owner" {
  count   = var.enable_firestore ? 1 : 0
  project = var.project_id
  role    = "roles/datastore.owner"
  member  = "serviceAccount:${google_service_account.cloud_build.email}"
}

# The service and the racer job both run as this account (racer.tf).
resource "google_project_iam_member" "cloud_run_datastore_user" {
  count   = var.enable_firestore ? 1 : 0
  project = var.project_id
  role    = "roles/datastore.user"
  member  = "serviceAccount:${google_service_account.cloud_run.email}"
}

# The observer reads due bookings and writes tee sheet grids, as it does in
# Cloud SQL today (observer.tf, observer_sql_client).
resource "google_project_iam_member" "observer_datastore_user" {
  count   = var.enable_firestore ? 1 : 0
  project = var.project_id
  role    = "roles/datastore.user"
  member  = "serviceAccount:${google_service_account.observer.email}"
}
