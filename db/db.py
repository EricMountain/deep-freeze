import sqlite3
import os
import time
from datetime import datetime, timezone

from dataclasses import dataclass

from .ddl import MaintainSchema


@dataclass
class Database():

    def __post_init__(self):
        # TODO check sanity
        home = os.getenv('HOME')
        rcdir = '.deep-freeze-backups'
        # TODO create directory if it does not exist
        self.db_path = os.path.join(home, rcdir, "deep-freeze-backups.db")
        # self.db_path = "deep-freeze-dev.db"

        self.connection = sqlite3.connect(self.db_path)
        self.connection.row_factory = sqlite3.Row

        MaintainSchema(self.connection)

    def prepare_backup(self, client_fqdn, backup_root):
        # Scoped to this config's own rows: prepare_backup() only ever runs for one
        # config at a time (RunLock prevents overlapping processes), but scoping it
        # anyway means it can't clobber another config's in-flight staging state if
        # a prior crash left pending_upload leftovers for more than one config.
        with self.connection:
            cursor = self.connection.cursor()
            cursor.execute('''
                  delete from file_archive_records
                  where status = 'pending_upload'
                  and file_id in (select file_id from files
                                    where client_fqdn = ? and backup_root = ?)
                  ''', (client_fqdn, backup_root))

        with self.connection:
            cursor = self.connection.cursor()
            # A pending_upload archive with no file_archive_records at all never got as
            # far as having a file added to it, so it was never uploaded to S3 either -
            # safe to drop regardless of which config created it.
            cursor.execute('''
                  delete from s3_archives
                  where status = 'pending_upload'
                  and (archive_id in (select far.archive_id
                                         from file_archive_records far
                                        inner join files f on f.file_id = far.file_id
                                        where f.client_fqdn = ? and f.backup_root = ?)
                       or archive_id not in (select archive_id from file_archive_records))
                  ''', (client_fqdn, backup_root))

        with self.connection:
            cursor = self.connection.cursor()
            cursor.execute('''
                  update files
                  set new_size = null,
                      new_modification = null,
                      new_status = null
                  where client_fqdn = ?
                  and backup_root = ?
                  and new_status is not null
                  ''', (client_fqdn, backup_root))

    def set_sweep_mark(self, client_fqdn, backup_root):
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  update files
                  set sweep_mark = 'absent'
                  where client_fqdn = ?
                  and backup_root = ?
                  '''
            cursor.execute(query, (client_fqdn, backup_root))

    def update_deleted_files_new_status(self, client_fqdn, backup_root):
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  update files
                  set new_status = 'absent'
                  where client_fqdn = ?
                  and backup_root = ?
                  and sweep_mark = 'absent'
                  '''
            cursor.execute(query, (client_fqdn, backup_root))

        # Get the ids of archives that contained the previous "last backup" of files
        # that have been deleted, and the space occupied by those files
        entries = []
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  select sum(f.size) size, f.last_archive_id archive_id
                  from files f
                  where new_status = 'absent'
                  group by f.last_archive_id
                  '''
            cursor.execute(query)

            for row in cursor:
                entry = {}
                for col in row.keys():
                    entry[col] = row[col]
                entries.append(entry)

        self.update_superseded_archives(entries, None)

        # Flag previous file backup records as deleted
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  update file_archive_records
                  set status = 'deleted'
                  where file_id in (select file_id
                                    from files
                                    where new_status = 'absent'
                                    and client_fqdn = ?
                                    and backup_root = ?)
                  '''
            cursor.execute(query, (client_fqdn, backup_root))

        # Update file sizes etc with the latest values
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  update files
                  set status = new_status,
                     new_size = null,
                     new_modification = null,
                     new_status = null,
                     force_backup = 'N'
                  where new_status = 'absent'
                  '''
            cursor.execute(query)

    def update_superseded_archives(self, entries, new_archive_id: int):
        for entry in entries:
            # Remove superseded file size amounts from relevant size of previous archives
            with self.connection:
                cursor = self.connection.cursor()
                query = '''
                     update s3_archives
                     set relevant_size = relevant_size - ?
                     where archive_id = ?
                     '''
                cursor.execute(query, (entry["size"], entry["archive_id"]))

            # Flag previous file backup records as superseded
            if new_archive_id is not None:
                with self.connection:
                    cursor = self.connection.cursor()
                    query = '''
                        update file_archive_records
                        set status = 'superseded'
                        where status != 'superseded'
                        and file_id in (select file_id from file_archive_records where archive_id = ?)
                        and archive_id != ?
                        '''
                    cursor.execute(query, (new_archive_id, new_archive_id))

    def mark_files_for_backup(self, client_fqdn, backup_root):
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  update files
                  set force_backup = 'Y'
                  where client_fqdn = ?
                  and backup_root = ?
                  and sweep_mark = 'present'
                  and (new_size != size or new_modification != modification)
                  '''
            cursor.execute(query, (client_fqdn, backup_root))

    def get_files_to_backup(self, client_fqdn, backup_root) -> []:
        entries = []
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  select relative_path, new_size, new_modification, file_id
                  from files
                  where client_fqdn = ?
                  and backup_root = ?
                  and force_backup = 'Y'
                  '''
            cursor.execute(query, (client_fqdn, backup_root))

            for row in cursor:
                entry = {}
                for col in row.keys():
                    entry[col] = row[col]
                entries.append(entry)

        return entries

    def new_archive(self, cloud: str, region: str, bucket: str, name: str) -> int:
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  insert into s3_archives(cloud, region, bucket, archive_file_name, total_size, relevant_size, status)
                  values(?,?,?,?,?,?,?)
                  '''
            cursor.execute(query, (cloud, region, bucket,
                           name, 0, 0, "pending_upload"))

        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  select archive_id
                  from s3_archives
                  where cloud = ?
                  and region = ?
                  and bucket = ?
                  and archive_file_name = ?
                  '''
            cursor.execute(query, (cloud, region, bucket, name))

            for row in cursor:
                return int(row["archive_id"])

    def archive_uploaded(self, archive_id: int, total_size: int):
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  update s3_archives
                  set status = 'uploaded',
                        total_size = ?,
                        relevant_size = ?
                  where archive_id = ?
                  '''
            cursor.execute(query, (total_size, total_size, archive_id))

        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  update file_archive_records
                  set status = 'uploaded'
                  where archive_id = ?
                  '''
            cursor.execute(query, (archive_id,))

        # Get the ids of archives that contained the previous "last backup" of files
        # backed up in this archive, and the space occupied by those files
        entries = []
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  select sum(f.size) size, f.last_archive_id archive_id
                  from files f inner join file_archive_records far on (f.file_id = far.file_id)
                  where far.archive_id = ?
                  group by f.last_archive_id
                  '''
            cursor.execute(query, (archive_id,))

            for row in cursor:
                entry = {}
                for col in row.keys():
                    entry[col] = row[col]
                entries.append(entry)

        self.update_superseded_archives(entries, archive_id)

        # Update file sizes etc with the latest values
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  update files
                  set last_archive_id = ?,
                     size = new_size,
                     modification = new_modification,
                     status = new_status,
                     new_size = null,
                     new_modification = null,
                     new_status = null,
                     force_backup = 'N'
                  where file_id in (select file_id from file_archive_records where archive_id = ?)
                  '''
            cursor.execute(query, (archive_id, archive_id))

    def add_file_to_archive(self, archive_id: int, file_id: int, size: int, modification: str):
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  insert into file_archive_records(file_id, archive_id, file_size, file_modification, status)
                  values(?,?,?,?,?)
                  '''
            cursor.execute(query, (file_id, archive_id, size,
                           modification, "pending_upload"))

    def get_archives_to_delete(self, cloud: str, region: str, bucket: str, backup_root: str):
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  select s3.archive_file_name, s3.total_size, s3.relevant_size, s3.status, s3.archive_id, s3.created
                  from s3_archives as s3
                  inner join backup_client_configs as cc using (cloud, region, bucket)
                  where cc.cloud = ?
                  and cc.region = ?
                  and cc.bucket = ?
                  and cc.backup_root = ?
                  and s3.status = 'uploaded'
                  -- TODO: this will allow partially relevant archives to stick around longer
                  -- TODO: factor in the size relative to the target size
                  -- and julianday('now') - julianday(s3.created) > 180 + (s3.relevant_size / s3.total_size) * 180
                  -- TODO: remove this so we can handle partially relevant archives too
                  and s3.relevant_size = 0
                  and julianday('now') - julianday(s3.created) > 180
                  -- Ensures archives we're considering belong to the client_config
                  and s3.archive_id in (select distinct far.archive_id
                              from file_archive_records as far
                              inner join files as f using (file_id)
                              where far.archive_id = s3.archive_id
                              and f.client_fqdn = cc.client_fqdn
                              and f.backup_root = cc.backup_root)
                  '''
            cursor.execute(query, (cloud, region, bucket, backup_root))

            entries = []
            for row in cursor:
                entry = {}
                for col in row.keys():
                    entry[col] = row[col]
                entries.append(entry)

            return entries

    def get_archive_stats(self, cloud: str, region: str, bucket: str, backup_root: str):
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  select s3.archive_file_name, s3.total_size, s3.relevant_size, s3.status, s3.archive_id, s3.created
                  from s3_archives as s3
                  inner join backup_client_configs as cc using (cloud, region, bucket)
                  where cc.cloud = ?
                  and cc.region = ?
                  and cc.bucket = ?
                  and cc.backup_root = ?
                  and s3.status = 'uploaded'
                  and julianday('now') - julianday(s3.created) > 180
                  -- Ensures archives we're considering belong to the client_config
                  and s3.archive_id in (select distinct far.archive_id
                              from file_archive_records as far
                              inner join files as f using (file_id)
                              where far.archive_id = s3.archive_id
                              and f.client_fqdn = cc.client_fqdn
                              and f.backup_root = cc.backup_root)
                  '''
            cursor.execute(query, (cloud, region, bucket, backup_root))

            entries = []
            for row in cursor:
                entry = {}
                for col in row.keys():
                    entry[col] = row[col]
                entries.append(entry)

            return entries

    def _set_archive_status(self, archive_id: int, status: str):
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  update s3_archives
                  set status = ?
                  where archive_id = ?
                  '''
            cursor.execute(query, (status, archive_id))

    def flag_archive_pending_deletion(self, archive_id: int):
        self._set_archive_status(archive_id, 'pending_deletion')

    def flag_archives_to_delete(self, cloud: str, region: str, bucket: str, backup_root: str):
        rows = self.get_archives_to_delete(cloud, region, bucket, backup_root)
        for row in rows:
            arch_name = row['archive_file_name']
            id = row['archive_id']
            relevant = row['relevant_size']
            total = row['total_size']
            status = row['status']
            created = row['created']

            parser_dt = datetime.now(timezone.utc)
            created_dt = parser_dt.strptime(created, "%Y-%m-%d %H:%M:%S")

            now_dt = datetime.utcnow()
            age_dt = now_dt - created_dt

            # Corner case: archive may contain only zero-length files, in which case total == 0
            if total != 0:
                pct = relevant * 100 / total
            else:
                pct = -1.0
            print(
                f"Pending deletion: {arch_name} ({id}) {pct:.2f}% relevant ({relevant}/{total}), age: {age_dt}")
            self.flag_archive_pending_deletion(id)

    def count_config_archives(self, cloud: str, region: str, bucket: str,
                              client_fqdn: str, backup_root: str) -> int:
        rows = self._fetch_all('''
              select count(*) as n
              from s3_archives as s3
              inner join backup_client_configs as cc using (cloud, region, bucket)
              where cc.cloud = ?
              and cc.region = ?
              and cc.bucket = ?
              and cc.client_fqdn = ?
              and cc.backup_root = ?
              and s3.status = 'uploaded'
              -- Ensures archives we're considering belong to the client_config
              and s3.archive_id in (select distinct far.archive_id
                          from file_archive_records as far
                          inner join files as f using (file_id)
                          where far.archive_id = s3.archive_id
                          and f.client_fqdn = cc.client_fqdn
                          and f.backup_root = cc.backup_root)
              ''', (cloud, region, bucket, client_fqdn, backup_root))
        return rows[0]["n"] if rows else 0

    def get_archives_to_refresh(self, cloud: str, region: str, bucket: str,
                                client_fqdn: str, backup_root: str) -> list:
        # relevant_bytes is computed live (not read from s3_archives.relevant_size, which is
        # only trustworthy after Purge.fix_stats() has run for this cycle - see REFRESH_PLAN.md).
        # The alias is referenced in an outer WHERE/ORDER BY via a wrapping subquery, since
        # not all SQLite versions allow referring to a select-list alias directly.
        return self._fetch_all('''
              select archive_id, archive_file_name, total_size, created, relevant_bytes
              from (
                  select s3.archive_id as archive_id,
                         s3.archive_file_name as archive_file_name,
                         s3.total_size as total_size,
                         s3.created as created,
                         (select ifnull(sum(far.file_size), 0)
                            from file_archive_records as far
                           where far.archive_id = s3.archive_id
                             and far.status = 'uploaded') as relevant_bytes
                  from s3_archives as s3
                  inner join backup_client_configs as cc using (cloud, region, bucket)
                  where cc.cloud = ?
                  and cc.region = ?
                  and cc.bucket = ?
                  and cc.client_fqdn = ?
                  and cc.backup_root = ?
                  and s3.status = 'uploaded'
                  and s3.total_size > 0
                  -- Ensures archives we're considering belong to the client_config
                  and s3.archive_id in (select distinct far.archive_id
                              from file_archive_records as far
                              inner join files as f using (file_id)
                              where far.archive_id = s3.archive_id
                              and f.client_fqdn = cc.client_fqdn
                              and f.backup_root = cc.backup_root)
              ) as candidates
              where relevant_bytes > 0
              and relevant_bytes < total_size
              and julianday('now') - julianday(created)
                    > 180 + (cast(relevant_bytes as real) / total_size) * 180
              order by cast(relevant_bytes as real) / total_size asc, created asc
              ''', (cloud, region, bucket, client_fqdn, backup_root))

    def mark_archive_files_for_backup(self, archive_id: int, client_fqdn: str, backup_root: str) -> int:
        return self._execute('''
              update files
              set force_backup = 'Y'
              where client_fqdn = ?
              and backup_root = ?
              and sweep_mark = 'present'
              and new_status = 'present'
              and file_id in (select far.file_id
                                from file_archive_records as far
                               where far.archive_id = ?
                                 and far.status = 'uploaded')
              ''', (client_fqdn, backup_root, archive_id))

    def get_archives_pending_deletion(self, cloud: str, region: str, bucket: str, backup_root: str):
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                  select s3.archive_file_name, s3.archive_id
                  from s3_archives as s3
                  inner join backup_client_configs as cc using (cloud, region, bucket)
                  where cc.cloud = ?
                  and cc.region = ?
                  and cc.bucket = ?
                  and cc.backup_root = ?
                  and s3.status = 'pending_deletion'
                  -- Ensures archives we're considering belong to the client_config
                  and s3.archive_id in (select distinct far.archive_id
                              from file_archive_records as far
                              inner join files as f using (file_id)
                              where far.archive_id = s3.archive_id
                              and f.client_fqdn = cc.client_fqdn
                              and f.backup_root = cc.backup_root)
                  '''
            cursor.execute(query, (cloud, region, bucket, backup_root))

            entries = []
            for row in cursor:
                entry = {}
                for col in row.keys():
                    entry[col] = row[col]
                entries.append(entry)

            return entries

    def flag_archive_deleted(self, archive_id: int):
        self._set_archive_status(archive_id, 'deleted')

    def find_file(self, backup_root: str, file: str):
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                        select file_id
                        from files
                        where backup_root = ?
                        and relative_path like ?
                    '''
            cursor.execute(query, (backup_root, file))

            entries = []
            for row in cursor:
                entry = {}
                for col in row.keys():
                    entry[col] = row[col]
                entries.append(entry)

            return entries

    def find_file_archives(self, file_id: str):
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                        select file_id, archive_id, file_size, file_modification, status
                        from file_archive_records
                        where file_id = ?
                        and status in ('uploaded', 'superseded')
                    '''
            cursor.execute(query, (file_id,))

            entries = []
            for row in cursor:
                entry = {}
                for col in row.keys():
                    entry[col] = row[col]
                entries.append(entry)

            return entries

    def get_archive_details(self, archive_id: str):
        with self.connection:
            cursor = self.connection.cursor()
            query = '''
                        select archive_id, bucket, archive_file_name
                        from s3_archives
                        where archive_id = ?
                    '''
            cursor.execute(query, (archive_id,))

            entries = []
            for row in cursor:
                entry = {}
                for col in row.keys():
                    entry[col] = row[col]
                entries.append(entry)

            return entries

    # -- Helpers -----------------------------------------------------------

    def _fetch_all(self, query: str, params=()) -> list:
        with self.connection:
            cursor = self.connection.cursor()
            cursor.execute(query, params)

            entries = []
            for row in cursor:
                entry = {}
                for col in row.keys():
                    entry[col] = row[col]
                entries.append(entry)

            return entries

    def _execute(self, query: str, params=()) -> int:
        with self.connection:
            cursor = self.connection.cursor()
            cursor.execute(query, params)
            return cursor.rowcount

    # -- Backup client configs (CRUD) -------------------------------------

    def list_client_configs(self, status: str = None) -> list:
        query = '''
              select client_fqdn, backup_root, status, cloud, region, bucket,
                     credentials, key_file_path
              from backup_client_configs
              '''
        params = ()
        if status is not None:
            query += ' where status = ?'
            params = (status,)
        query += ' order by client_fqdn, backup_root'
        return self._fetch_all(query, params)

    def get_client_config(self, client_fqdn: str, backup_root: str) -> dict:
        rows = self._fetch_all('''
              select client_fqdn, backup_root, status, cloud, region, bucket,
                     credentials, key_file_path
              from backup_client_configs
              where client_fqdn = ?
              and backup_root = ?
              ''', (client_fqdn, backup_root))
        return rows[0] if rows else None

    def get_config_options(self, client_fqdn: str, backup_root: str) -> list:
        return self._fetch_all('''
              select key, value
              from backup_client_configs_options
              where client_fqdn = ?
              and backup_root = ?
              order by key
              ''', (client_fqdn, backup_root))

    def get_config_exclusions(self, client_fqdn: str, backup_root: str) -> list:
        return self._fetch_all('''
              select pattern
              from backup_client_configs_exclusions
              where client_fqdn = ?
              and backup_root = ?
              order by pattern
              ''', (client_fqdn, backup_root))

    def count_config_files(self, client_fqdn: str, backup_root: str) -> int:
        rows = self._fetch_all('''
              select count(*) as n
              from files
              where client_fqdn = ?
              and backup_root = ?
              and status = 'present'
              ''', (client_fqdn, backup_root))
        return rows[0]["n"] if rows else 0

    def set_client_config_status(self, client_fqdn: str, backup_root: str, status: str) -> int:
        return self._execute('''
              update backup_client_configs
              set status = ?
              where client_fqdn = ?
              and backup_root = ?
              ''', (status, client_fqdn, backup_root))

    def delete_client_config(self, client_fqdn: str, backup_root: str) -> int:
        # Remove the config and its dependent options/exclusions. File and
        # archive history rows are left intact on purpose (they record what was
        # already uploaded to S3); re-adding the same config re-attaches them.
        self._execute('''
              delete from backup_client_configs_options
              where client_fqdn = ? and backup_root = ?
              ''', (client_fqdn, backup_root))
        self._execute('''
              delete from backup_client_configs_exclusions
              where client_fqdn = ? and backup_root = ?
              ''', (client_fqdn, backup_root))
        return self._execute('''
              delete from backup_client_configs
              where client_fqdn = ? and backup_root = ?
              ''', (client_fqdn, backup_root))

    def set_config_option(self, client_fqdn: str, backup_root: str, key: str, value: str) -> int:
        return self._execute('''
              insert into backup_client_configs_options(client_fqdn, backup_root, key, value)
              values(?,?,?,?)
              on conflict(client_fqdn, backup_root, key) do update set value = excluded.value
              ''', (client_fqdn, backup_root, key, value))

    def delete_config_option(self, client_fqdn: str, backup_root: str, key: str) -> int:
        return self._execute('''
              delete from backup_client_configs_options
              where client_fqdn = ? and backup_root = ? and key = ?
              ''', (client_fqdn, backup_root, key))

    def add_config_exclusion(self, client_fqdn: str, backup_root: str, pattern: str) -> int:
        return self._execute('''
              insert or ignore into backup_client_configs_exclusions(client_fqdn, backup_root, pattern)
              values(?,?,?)
              ''', (client_fqdn, backup_root, pattern))

    def delete_config_exclusion(self, client_fqdn: str, backup_root: str, pattern: str) -> int:
        return self._execute('''
              delete from backup_client_configs_exclusions
              where client_fqdn = ? and backup_root = ? and pattern = ?
              ''', (client_fqdn, backup_root, pattern))

    # -- Searching backups (files & archives) -----------------------------

    def search_files(self, pattern: str = None, client_fqdn: str = None,
                     backup_root: str = None, status: str = None) -> list:
        query = '''
              select f.file_id, f.client_fqdn, f.backup_root, f.relative_path,
                     f.size, f.modification, f.status, f.last_archive_id,
                     s3.archive_file_name as last_archive_name
              from files f
              left join s3_archives s3 on (f.last_archive_id = s3.archive_id)
              where 1 = 1
              '''
        params = []
        if pattern is not None:
            query += ' and f.relative_path like ?'
            params.append(pattern)
        if client_fqdn is not None:
            query += ' and f.client_fqdn = ?'
            params.append(client_fqdn)
        if backup_root is not None:
            query += ' and f.backup_root = ?'
            params.append(backup_root)
        if status is not None:
            query += ' and f.status = ?'
            params.append(status)
        query += ' order by f.client_fqdn, f.backup_root, f.relative_path'
        return self._fetch_all(query, tuple(params))

    def search_archives(self, name_pattern: str = None, status: str = None,
                        cloud: str = None, region: str = None, bucket: str = None) -> list:
        query = '''
              select archive_id, cloud, region, bucket, archive_file_name,
                     total_size, relevant_size, status, created
              from s3_archives
              where 1 = 1
              '''
        params = []
        if name_pattern is not None:
            query += ' and archive_file_name like ?'
            params.append(name_pattern)
        if status is not None:
            query += ' and status = ?'
            params.append(status)
        if cloud is not None:
            query += ' and cloud = ?'
            params.append(cloud)
        if region is not None:
            query += ' and region = ?'
            params.append(region)
        if bucket is not None:
            query += ' and bucket = ?'
            params.append(bucket)
        query += ' order by created'
        return self._fetch_all(query, tuple(params))
