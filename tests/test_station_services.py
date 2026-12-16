from datetime import timedelta

from sqlalchemy import event

from app.db.models import Device
from app.services.devices import detail_device, list_devices
from app.services.history import get_history
from app.services.overview import get_overview


def test_direct_station_reads_need_no_admin_and_do_not_write(station):
    client, database, clock, device_id, release_id = station
    now = clock[0]
    with database.session() as db, db.begin():
        db.get(Device, device_id).last_seen_at = now - timedelta(minutes=61)
    statements = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        statements.append(statement.lstrip().split()[0].upper())

    event.listen(database.engine, "before_cursor_execute", capture)
    try:
        with database.session() as db:
            assert list_devices(db, now=now, state="offline")["items"][0]["id"] == device_id
            assert detail_device(db, device_id, now=now)["contact_state"] == "offline"
            assert get_history(db, device_id, release_id=release_id) == {
                "items": [],
                "next_cursor": None,
            }
            counts = get_overview(db, now=now, directory=client.app.state.storage.firmware_dir)
            assert counts == {
                "offline": 1,
                "unknown": 0,
                "failed": 0,
                "rolled_back": 0,
                "unavailable": 0,
            }
            assert not db.new and not db.dirty and not db.deleted
    finally:
        event.remove(database.engine, "before_cursor_execute", capture)
    assert not {"INSERT", "UPDATE", "DELETE", "REPLACE", "COMMIT"}.intersection(statements)
    (client.app.state.storage.firmware_dir / ("b" * 64 + ".bin")).unlink()
    with database.session() as db:
        assert (
            get_overview(db, now=now, directory=client.app.state.storage.firmware_dir)[
                "unavailable"
            ]
            == 1
        )
