from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_backup_freshness_service_runs_check_as_deploy_without_privileges():
    service = (ROOT / "scripts" / "topsbottg-backup-check.service.in").read_text()
    assert "Type=oneshot" in service
    assert "User=@DEPLOY_USER@" in service
    assert "WorkingDirectory=@PROJECT_DIR@" in service
    assert 'ExecStart=/bin/bash "@PROJECT_DIR@/scripts/backup.sh" --check' in service
    assert "UMask=0077" in service
    assert "TimeoutStartSec=30" in service
    assert "sudo" not in service


def test_backup_freshness_timer_runs_hourly_at_15_utc():
    timer = (ROOT / "scripts" / "topsbottg-backup-check.timer").read_text()
    assert "OnCalendar=*-*-* *:15:00 UTC" in timer
    assert "Persistent=true" in timer
    assert "Unit=topsbottg-backup-check.service" in timer
    assert "WantedBy=timers.target" in timer
