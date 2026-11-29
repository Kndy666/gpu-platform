from datetime import datetime, timezone
import gzip
import json
import os

import pytest

from tenon_control.core.metrics_history import (
    DAY, HOUR, MINUTE, MIB, MetricsArchive, NoArchiveSpace, PendingMetrics, floor,
)

HOUR_START = floor(1_740_000_000, HOUR)


def sample(at, cpu, devices=None):
    return {
        "sampled_at": datetime.fromtimestamp(at, timezone.utc).isoformat(),
        "cpu": {"percent": cpu},
        "gpus": devices if devices else [],
    }


def test_archive_rolls_up_unique_samples_and_retains_gaps(tmp_path):
    archive = MetricsArchive(tmp_path, 32 * MIB, 0)
    blocks = {}
    pending = PendingMetrics()
    stamp = HOUR_START + 5
    received = sample(stamp, 0, [
        {"uuid": "device-0", "name": "Test GPU", "index": 0, "utilization_percent": 20},
        {"uuid": "device-1", "name": "Test GPU", "index": 1, "utilization_percent": 40},
    ])
    pending.add(1, received, stamp)
    pending.add(1, received, stamp)
    pending.add(1, sample(stamp + 20, 30), stamp + 20)
    assert pending.flush(archive, blocks, stamp + 90)
    assert next(iter(blocks)).read_bytes().startswith(b"\x1f\x8b")

    now = HOUR_START + HOUR + 90
    archive.maintain(blocks, now)
    archive.maintain(blocks, now)
    assert len(blocks) == 3
    current = archive.series(1, HOUR_START, HOUR_START + 120, "cpu", "", now)
    assert current["series"] == [
        [HOUR_START * 1000, 15, 0, 30, 2],
        [(HOUR_START + 60) * 1000, None, None, None, 0],
    ]
    card = archive.series(1, HOUR_START, HOUR_START + 60, "device_load", "model/Test GPU", now)
    assert card["series"][0][1:] == [30, 20, 40, 2]

    now += 8 * DAY
    archive.maintain(blocks, now)
    assert not archive.name(MINUTE, 1, HOUR_START).exists()
    old = archive.series(1, HOUR_START, HOUR_START + HOUR, "cpu", "", now)
    assert old["step"] == 900
    assert old["series"][0][1:] == [15, 0, 30, 2]
    now += 90 * DAY
    archive.maintain(blocks, now)
    assert len(blocks) == 1
    older = archive.series(1, HOUR_START, HOUR_START + HOUR, "cpu", "", now)
    assert older["step"] == HOUR and older["series"][0][1:] == [15, 0, 30, 2]
    archive.maintain(blocks, now + 365 * DAY)
    assert not blocks


def test_queries_share_blocks_across_metrics_and_archive_instances(tmp_path, monkeypatch):
    archive = MetricsArchive(tmp_path, 32 * MIB, 0)
    pending = PendingMetrics()
    for node, cpu in [(1, 10), (2, 20)]:
        received = sample(HOUR_START, cpu, [{"uuid": "device-0", "name": "GPU", "utilization_percent": 75}])
        pending.add(node, {**received, "memory": {"percent": 50}}, HOUR_START)
    pending.flush(archive, {}, HOUR_START + 90)
    reads = []
    open_block = gzip.open

    def track(path, *args, **kwargs):
        reads.append(path)
        return open_block(path, *args, **kwargs)

    monkeypatch.setattr(gzip, "open", track)
    for node, metric, expected in [(1, "cpu", 10), (2, "cpu", 20), (1, "memory", 50), (1, "device_load", 75)]:
        query = MetricsArchive(tmp_path, 32 * MIB, 0)
        result = query.series(node, HOUR_START, HOUR_START + MINUTE, metric, "", HOUR_START + 90)
        assert result["series"][0][1:] == [expected, expected, expected, 1]

    result["choices"]["device_load/device-0"]["model"] = "Changed"
    later = archive.series(1, HOUR_START, HOUR_START + MINUTE, "device_load", "", HOUR_START + 90)
    assert later["choices"]["device_load/device-0"]["model"] == "GPU"
    assert reads == [archive.name(MINUTE, node, HOUR_START) for node in (1, 2)]


@pytest.mark.parametrize("changed", ["mtime", "size"])
def test_query_reloads_a_replaced_block(tmp_path, changed):
    archive = MetricsArchive(tmp_path, 32 * MIB, 0)
    path = archive.name(MINUTE, 1, HOUR_START)

    def encode(value):
        return gzip.compress(json.dumps({
            "version": 1,
            "labels": {"cpu/": {"label": ""}},
            "points": {str(HOUR_START): {"cpu/": [value, value, value, 1]}},
        }).encode(), mtime=0)

    before, after = encode(10), encode(90)
    size = max(len(before), len(after))
    path.write_bytes(before.ljust(size, b"\0"))
    stat = path.stat()
    query = (1, HOUR_START, HOUR_START + MINUTE, "cpu", "", HOUR_START + 90)
    assert archive.series(*query)["series"][0][1] == 10

    replacement = tmp_path / "replacement"
    replacement.write_bytes(after.ljust(size + (1 if changed == "size" else 0), b"\0"))
    mtime = stat.st_mtime_ns + (2_000_000_000 if changed == "mtime" else 0)
    os.utime(replacement, ns=(stat.st_atime_ns, mtime))
    replacement.replace(path)
    updated = path.stat()
    assert (updated.st_mtime_ns != stat.st_mtime_ns) == (changed == "mtime")
    assert (updated.st_size != stat.st_size) == (changed == "size")
    assert archive.series(*query)["series"][0][1] == 90


def test_pending_updates_become_visible_only_after_the_block_is_saved(tmp_path, monkeypatch):
    archive = MetricsArchive(tmp_path, 32 * MIB, 0)
    pending = PendingMetrics()
    blocks = {}
    now = HOUR_START + 2 * MINUTE + 30
    pending.add(1, sample(HOUR_START, 10), HOUR_START)
    pending.flush(archive, blocks, HOUR_START + MINUTE + 30)
    query = (1, HOUR_START, HOUR_START + 2 * MINUTE, "cpu", "", now)

    def values():
        return [point[1] for point in archive.series(*query)["series"]]

    assert values() == [10, None]
    save = archive.save

    def save_after_check(step, node, start, data, existing_blocks):
        assert values() == [10, None]
        save(step, node, start, data, existing_blocks)

    monkeypatch.setattr(archive, "save", save_after_check)
    next_minute = HOUR_START + MINUTE
    pending.add(1, sample(next_minute, 20), next_minute)
    assert pending.flush(archive, blocks, now)
    assert values() == [10, 20]


def test_resolution_checks_a_daily_fallback_once_per_node(tmp_path, monkeypatch):
    archive = MetricsArchive(tmp_path, 32 * MIB, 0)
    day = floor(HOUR_START, DAY)
    start, end = day + DAY - HOUR, day + DAY + 4 * HOUR
    targets = [(node, date) for node in (1, 2) for date in (day, day + DAY)]
    for node, date in targets:
        hours = [str(day + DAY + 2 * HOUR)] if (node, date) == targets[-1] else []
        archive.save(900, node, date, {"labels": {}, "points": {}, "hours": hours}, {})
    checked = []
    read = archive.read

    def track(path, *, cached=False):
        assert cached
        checked.append(path)
        return read(path, cached=cached)

    monkeypatch.setattr(archive, "read", track)
    assert archive.resolution([1, 2], start, end, end) == 900
    assert checked == [archive.name(900, node, date) for node, date in targets]


@pytest.mark.parametrize("constraint", ["disk", "quota"])
def test_archive_respects_storage_limits_and_can_continue_writing(tmp_path, monkeypatch, constraint):
    archive = MetricsArchive(tmp_path, MIB, 2 * MIB)
    if constraint == "disk":
        monkeypatch.setattr(archive, "_free", lambda: 2 * MIB)
    else:
        archive.limit = 2 * os.statvfs(tmp_path).f_frsize
        monkeypatch.setattr(archive, "_free", lambda: 16 * MIB)
    pending = PendingMetrics()
    stamp = HOUR_START + 10
    pending.add(4, sample(stamp, 20), stamp)
    blocks = {}
    with pytest.raises(NoArchiveSpace):
        pending.flush(archive, blocks, stamp + 90)
    assert archive.status()["used_mib"] == 0
    assert list(tmp_path.iterdir()) == []

    stamp += 120
    pending.add(4, sample(stamp, 10), stamp)
    archive.limit = MIB
    monkeypatch.setattr(archive, "_free", lambda: 16 * MIB)
    assert pending.flush(archive, blocks, stamp + 90)
    report = archive.series(4, HOUR_START, stamp + 60, "cpu", "", stamp + 90)
    assert report["series"][0][-1] == 0
    assert report["series"][2][1:] == [10, 10, 10, 1]
