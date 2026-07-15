from dataclasses import dataclass
from datetime import datetime

from db import Database, ClientConfig

MIN_ARCHIVE_AGE_DAYS = 180        # S3 Glacier Deep Archive minimum charge duration
REFRESH_AGE_SPREAD_DAYS = 180     # eligible at 180 + relevance_ratio * 180 days
DEFAULT_MAX_ARCHIVES_PCT = 5
DEFAULT_MAX_BYTES = 2000000000    # 2GB of relevant data re-uploaded per run


@dataclass
class Refresh():
    """
    Picks the least-relevant, old-enough archives and force-backs-up the files they still
    hold, so the existing supersession/purge machinery drives them to relevant_size = 0 and
    deletes them - without ever touching Purge's own rules. See REFRESH_PLAN.md.
    """

    db: Database
    client_config: ClientConfig

    def run(self):
        if self.client_config.options.get(ClientConfig.REFRESH_ARCHIVES, ClientConfig.YES) == ClientConfig.NO:
            print("Refresh: disabled for this config")
            return

        max_archives_pct = self._int_option(
            ClientConfig.REFRESH_MAX_ARCHIVES_PCT, DEFAULT_MAX_ARCHIVES_PCT)
        max_bytes = self._int_option(
            ClientConfig.REFRESH_MAX_BYTES, DEFAULT_MAX_BYTES)

        total_archives = self.db.count_config_archives(
            self.client_config.cloud, self.client_config.region, self.client_config.bucket,
            self.client_config.client_fqdn, self.client_config.backup_root)
        if total_archives == 0:
            print("Refresh: 0/0 archives selected, 0 bytes to re-upload")
            return

        # 5% of 10 archives floors to 0, which would silently stall refresh forever.
        max_archives = max(1, int(total_archives * max_archives_pct / 100))

        candidates = self.db.get_archives_to_refresh(
            self.client_config.cloud, self.client_config.region, self.client_config.bucket,
            self.client_config.client_fqdn, self.client_config.backup_root)

        selected_count = 0
        selected_bytes = 0
        for candidate in candidates:
            relevant = candidate["relevant_bytes"]
            # Stop, don't skip: skipping ahead to smaller archives would starve the large
            # ones indefinitely, defeating the point of a *progressive* refresh.
            if selected_count + 1 > max_archives or selected_bytes + relevant > max_bytes:
                break

            selected_count += 1
            selected_bytes += relevant

            total = candidate["total_size"]
            pct = relevant * 100 / total if total else -1.0
            age = datetime.utcnow() - datetime.strptime(candidate["created"], "%Y-%m-%d %H:%M:%S")
            n_marked = self.db.mark_archive_files_for_backup(
                candidate["archive_id"], self.client_config.client_fqdn,
                self.client_config.backup_root)
            print(f"Refreshing: {candidate['archive_file_name']} ({candidate['archive_id']}) "
                  f"{pct:.2f}% relevant ({relevant}/{total}), age: {age}, {n_marked} files marked")

        print(f"Refresh: {selected_count}/{len(candidates)} archives selected, "
              f"{selected_bytes} bytes to re-upload")

    def _int_option(self, key: str, default: int) -> int:
        raw = self.client_config.options.get(key)
        if raw is None:
            return default
        try:
            return int(raw)
        except ValueError:
            print(f"Refresh: invalid value for {key} ({raw!r}), using default {default}")
            return default
