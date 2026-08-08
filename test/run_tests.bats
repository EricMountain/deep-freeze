#!/usr/bin/env -S bats -x --pretty --verbose-run
# For debugging: --show-output-of-passing-tests

setup_file() {
  export test_root2=$(mktemp -d)
  export temp_work_dir=$(mktemp -d)
}

setup() {
  bats_load_library 'bats-support'
  bats_load_library 'bats-assert'
}

@test "Create initial data set" {
    ./initial_setup.sh
}

# Test the run lock (RunLock, backup/lock.py)

@test "Reject a second run while the lock is already held" {
  local lock_file="${HOME}/.deep-freeze-backups/deep-freeze.lock"
  exec {lock_fd}>"${lock_file}"
  flock -n "${lock_fd}"

  run ../deep-freeze.py
  assert_failure 75
  assert_output --partial "already using"

  flock -u "${lock_fd}"
  exec {lock_fd}>&-
}

@test "Check the held-lock run left no trace in the DB" {
  # The lock is taken before any config is processed, so a rejected run must not
  # have created any files/archives. "Run backup 1" below proves a normal run
  # still succeeds once the lock is free.
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db "select count(*) from files"
  assert_output "0"
}

# Test automatic backups

@test "Run backup 1" {
  run ../deep-freeze.py
  assert_success
}

@test "Check test_root files have been loaded" {
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from files where backup_root = '${test_root}'"
  assert_output "5"
}

@test "Check deep-freeze files have been loaded too" {
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from files where backup_root = '${HOME}/.deep-freeze-backups'"
  assert_output "1"
}

@test "Check test_root has been backed up" {
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from files f inner join file_archive_records far using (file_id) where f.backup_root = '${test_root}' and far.status='uploaded'"
  assert_output "5"
}

@test "Check deep-freeze DB has been backed up" {
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from files f inner join file_archive_records far using (file_id) where f.backup_root = '${HOME}/.deep-freeze-backups' and far.status='uploaded'"
  assert_output "1"
}

@test "Check test_root2 has not been loaded as it is manually backed up" {
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from files where backup_root = '${test_root2}'"
  assert_output "0"
}

@test "Ensure archive name will change for next backup (1)" {
  run sleep 1
  assert_success
}

# Verify backups are incremental and that new exclusions are honoured

@test "Make a change in test_root" {
  # Ensure the size is different so we detect a change
  dd if=/dev/urandom of="${test_root}/d1/e2/f2/f2_1.dat" bs=1k count=3
}

@test "Add a file exclusion" {
  sqlite3 -echo -header ~/.deep-freeze-backups/deep-freeze-backups.db \
    "insert into backup_client_configs_exclusions(client_fqdn, backup_root, pattern) values ('test-host', '${test_root}', '/d1/e2/f2/not_initially_excluded_file3\.dat')"
}

@test "Run backup 2" {
  run ../deep-freeze.py
  assert_success
}

@test "Check superseded and uploaded file counts including deep-freeze database" {
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from file_archive_records where status='uploaded'"
  assert_output "5"

  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from file_archive_records where status='superseded'"
  assert_output "2"
}

@test "Check newly excluded file is considered deleted" {
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from files where relative_path = 'd1/e2/f2/not_initially_excluded_file3.dat' and status = 'absent'"
  assert_output "1"

  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from file_archive_records where status='deleted'"
  assert_output "1"
}

@test "Delete a file" {
  run rm "${test_root}/a1/b1/c1/c1_1.dat"
  assert_success
}

@test "Run backup 3" {
  run ../deep-freeze.py
  assert_success
}

@test "Check deleted file detected" {
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from files where relative_path = 'a1/b1/c1/c1_1.dat' and status = 'absent'"
  assert_output "1"

  # File excluded above is deleted too
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from file_archive_records where status='deleted'"
  assert_output "2"
}

# Test manual backups

@test "Make a change in test_root that will not be backed up" {
  # Ensure the size is different so we detect a change
  dd if=/dev/urandom of="${test_root}/d1/e2/f2/f2_1.dat" bs=1k count=4
}

@test "Run test_root2 backup" {
  run ../deep-freeze-manual.py --cloud-provider=aws --region=eu-north-1 --client-name="test-host" --backup-root="${test_root2}"
  assert_success
}

@test "Check test_root2 has been loaded" {
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from files where backup_root = '${test_root2}'"
  assert_output "1"
}

@test "Check test_root2 has been backed up" {
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from files f inner join file_archive_records far using (file_id) where far.status='uploaded' and f.backup_root = '${HOME}/.deep-freeze-backups'"
  assert_output "1"
}

@test "Check the change in test_root was not backed up" {
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from files where relative_path = 'd1/e2/f2/f2_1.dat' and size = 3072"
  assert_output "1"
}

@test "Check manual backup used configured temp directory" {
  run bash -c "find ${temp_work_dir} | wc -l"
  assert_output "5"
}

# Test file restore command generator

@test "Prepare file restore" {
  cd "${test_root}"
  run /deep-freeze/deep-freeze-restore.py --client-name="test-host" --backup-root="${test_root}" --target=d1/e2/f2/f2_1.dat
  assert_success
}

# Test purge of superseded archives

@test "Ensure all test_root files are updated relative to first backup" {
  for f in $(find ${test_root} -type f) ; do
    dd if=/dev/urandom of="${f}" bs=1k count=3
  done
}

@test "Ensure archive name will change for next backup (2)" {
  run sleep 1
  assert_success
}

@test "Run backup 4" {
  run ../deep-freeze.py
  assert_success
}

@test "Increase age of first two archives" {
  run sqlite3 -echo ~/.deep-freeze-backups/deep-freeze-backups.db \
    "update s3_archives set created = '$(date -d "7 months ago" "+%Y-%m-%d %H:%M:%S")' where archive_id in (1, 2)"
  assert_success
}

@test "Run backup 5" {
  run ../deep-freeze.py
  assert_success
}

@test "Check old superseded archives have been deleted" {
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from s3_archives where status='deleted'"
  assert_output "2"
}

# Test the deep-freeze-ctl management CLI

@test "ctl lists existing configs" {
  run ../deep-freeze-ctl.py config list
  assert_success
  assert_output --partial "${test_root}"
  assert_output --partial "test-host"
}

@test "ctl searches backed-up files" {
  run ../deep-freeze-ctl.py files search --pattern '%f2_1.dat' --backup-root "${test_root}"
  assert_success
  assert_output --partial "f2_1.dat"
}

@test "ctl searches uploaded archives" {
  run ../deep-freeze-ctl.py archives search --status uploaded
  assert_success
  assert_output --partial ".tar.gz"
}

@test "ctl adds a throwaway config with an exclusion" {
  run ../deep-freeze-ctl.py config add --aws-profile=toto --bucket=bucket \
    --client-name="test-host" --backup-root=/tmp/ctl_test_root \
    --key-file=/deep-freeze/test/key --manual-only --exclude '/junk/.*'
  assert_success

  run ../deep-freeze-ctl.py config show --client-name="test-host" --backup-root=/tmp/ctl_test_root
  assert_success
  assert_output --partial "manual_only = Y"
  assert_output --partial "/junk/.*"
}

@test "ctl manages exclusions and options on a config" {
  run ../deep-freeze-ctl.py exclude add --client-name="test-host" \
    --backup-root=/tmp/ctl_test_root --pattern '/more/.*'
  assert_success

  run ../deep-freeze-ctl.py exclude list --client-name="test-host" --backup-root=/tmp/ctl_test_root
  assert_output --partial "/more/.*"

  run ../deep-freeze-ctl.py exclude remove --client-name="test-host" \
    --backup-root=/tmp/ctl_test_root --pattern '/junk/.*'
  assert_success

  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from backup_client_configs_exclusions where backup_root='/tmp/ctl_test_root'"
  assert_output "1"

  run ../deep-freeze-ctl.py config disable --client-name="test-host" --backup-root=/tmp/ctl_test_root
  assert_success

  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select status from backup_client_configs where backup_root='/tmp/ctl_test_root'"
  assert_output "inactive"
}

@test "ctl deletes a config but keeps file history" {
  run ../deep-freeze-ctl.py config delete --client-name="test-host" \
    --backup-root=/tmp/ctl_test_root --force
  assert_success

  # Config, options and exclusions are gone
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from backup_client_configs where backup_root='/tmp/ctl_test_root'"
  assert_output "0"

  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from backup_client_configs_exclusions where backup_root='/tmp/ctl_test_root'"
  assert_output "0"

  # An existing (real) config's file history is untouched
  run ../deep-freeze-ctl.py files search --backup-root "${test_root}"
  assert_success
  assert_output --partial "file(s)"
}

# Test progressive archive refresh

@test "Capture current archive for a still-live file before refresh" {
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select last_archive_id from files where backup_root = '${test_root}' and relative_path = 'd1/e1/f1/f1_1.dat'"
  assert_success
  echo "${output}" > "${temp_work_dir}/refresh_old_archive_id"
}

@test "Back-date every remaining uploaded archive well past the refresh ceiling" {
  run sqlite3 -echo ~/.deep-freeze-backups/deep-freeze-backups.db \
    "update s3_archives set created = '$(date -d "18 months ago" "+%Y-%m-%d %H:%M:%S")' where status = 'uploaded'"
  assert_success
}

@test "Delete one file, leaving others, so the current archive becomes partially relevant" {
  run rm "${test_root}/a1/b1/c1/c1_2.dat"
  assert_success
}

@test "Run backup 6 (should trigger refresh)" {
  run ../deep-freeze.py
  assert_success
}

@test "Check refresh re-uploaded the still-live file into a new archive" {
  old_archive_id=$(cat "${temp_work_dir}/refresh_old_archive_id")

  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select last_archive_id from files where backup_root = '${test_root}' and relative_path = 'd1/e1/f1/f1_1.dat'"
  assert_success
  refute_output "${old_archive_id}"
  echo "${output}" > "${temp_work_dir}/refresh_new_archive_id"

  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from file_archive_records far inner join files f using (file_id)
     where f.backup_root = '${test_root}' and f.relative_path = 'd1/e1/f1/f1_1.dat'
     and far.archive_id = ${old_archive_id} and far.status = 'superseded'"
  assert_output "1"

  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from file_archive_records far inner join files f using (file_id)
     where f.backup_root = '${test_root}' and f.relative_path = 'd1/e1/f1/f1_1.dat'
     and far.status = 'uploaded'"
  assert_output "1"
}

@test "Check the fully-superseded old archive was purged in the same run" {
  old_archive_id=$(cat "${temp_work_dir}/refresh_old_archive_id")

  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select status from s3_archives where archive_id = ${old_archive_id}"
  assert_output "deleted"
}

@test "Set a tiny refresh byte budget" {
  run ../deep-freeze-ctl.py config set-option --client-name="test-host" --backup-root="${test_root}" \
    --key=refresh_max_bytes --value=1
  assert_success
}

@test "Back-date the new archive and delete another file to make it partial again" {
  new_archive_id=$(cat "${temp_work_dir}/refresh_new_archive_id")

  run sqlite3 -echo ~/.deep-freeze-backups/deep-freeze-backups.db \
    "update s3_archives set created = '$(date -d "18 months ago" "+%Y-%m-%d %H:%M:%S")' where archive_id = ${new_archive_id}"
  assert_success

  run rm "${test_root}/d1/e2/f2/f2_1.dat"
  assert_success
}

@test "Run backup 7 (refresh should be blocked by the byte cap)" {
  run ../deep-freeze.py
  assert_success
}

@test "Check the capped archive was not refreshed" {
  new_archive_id=$(cat "${temp_work_dir}/refresh_new_archive_id")

  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select status from s3_archives where archive_id = ${new_archive_id}"
  assert_output "uploaded"

  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select last_archive_id from files where backup_root = '${test_root}' and relative_path = 'd1/e1/f1/f1_1.dat'"
  assert_output "${new_archive_id}"
}

@test "Unset the refresh byte budget" {
  run ../deep-freeze-ctl.py config unset-option --client-name="test-host" --backup-root="${test_root}" \
    --key=refresh_max_bytes
  assert_success
}

# Test that prepare_backup() is scoped to the config it's about to run (db.Database.prepare_backup),
# not global across the whole DB - this is what makes it safe for one config's prepare_backup() to
# run while another config still has "pending_upload"-style staging state around.

@test "Fabricate leftover pending-upload state for a config this run won't touch" {
  # test_root2 is manual_only, so a scheduled `deep-freeze.py` run never calls
  # Backup(test_root2 config).run() itself - it must not touch this fabricated
  # "leftover crash" state via some *other* config's prepare_backup() either.
  file_id=$(sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select file_id from files where backup_root = '${test_root2}' limit 1")
  [ -n "${file_id}" ]
  echo "${file_id}" > "${temp_work_dir}/scoping_file_id"

  run sqlite3 ~/.deep-freeze-backups/deep-freeze-backups.db \
    "insert into s3_archives (cloud, region, bucket, archive_file_name, total_size, relevant_size, status)
     values ('aws', 'eu-north-1', 'bucket', 'fake-pending-archive-for-scoping-test', 100, 100, 'pending_upload')"
  assert_success

  run sqlite3 ~/.deep-freeze-backups/deep-freeze-backups.db \
    "insert into file_archive_records (file_id, archive_id, file_size, file_modification, status)
     select f.file_id, s3.archive_id, f.size, f.modification, 'pending_upload'
     from s3_archives s3, files f
     where s3.archive_file_name = 'fake-pending-archive-for-scoping-test'
     and f.file_id = ${file_id}"
  assert_success

  run sqlite3 ~/.deep-freeze-backups/deep-freeze-backups.db \
    "update files set new_size = size, new_modification = modification, new_status = 'present'
     where file_id = ${file_id}"
  assert_success
}

@test "Run backup 8 (other configs' prepare_backup must not wipe the untouched config's state)" {
  run ../deep-freeze.py
  assert_success
}

@test "Check the untouched config's fabricated pending archive survived" {
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select status from s3_archives where archive_file_name = 'fake-pending-archive-for-scoping-test'"
  assert_output "pending_upload"
}

@test "Check the untouched config's fabricated file_archive_record survived" {
  file_id=$(cat "${temp_work_dir}/scoping_file_id")
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select count(*) from file_archive_records where file_id = ${file_id} and status = 'pending_upload'"
  assert_output "1"
}

@test "Check the untouched config's staging columns were not nulled" {
  file_id=$(cat "${temp_work_dir}/scoping_file_id")
  run sqlite3 -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
    "select new_status from files where file_id = ${file_id}"
  assert_output "present"
}

# Debugging

# @test "Force error to get DB contents" {
#   sqlite3 -echo -header -readonly ~/.deep-freeze-backups/deep-freeze-backups.db \
#       "select * from files; select * from file_archive_records; select * from s3_archives; select * from backup_client_configs; select * from backup_client_configs_options"
#   find ${temp_work_dir}
#   exit 1
# }

