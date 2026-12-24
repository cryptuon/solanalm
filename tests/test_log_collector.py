import logging
from datetime import datetime, timezone

from core.nodes.api.collectors.log_collector import LogCollector, LogHandler


def test_handler_and_manual_entries_are_comparable():
    collector = LogCollector()
    record = logging.LogRecord('test', logging.INFO, __file__, 1, 'from handler', None, None)
    LogHandler(collector).emit(record)
    collector.add_log('manual')

    logs = collector.get_logs()
    assert {entry['message'] for entry in logs} == {'from handler', 'manual'}
    assert len(collector.get_logs(since=datetime(2000, 1, 1, tzinfo=timezone.utc))) == 2
