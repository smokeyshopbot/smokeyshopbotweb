"""Per-job measurements without a database operation per metric."""
from contextlib import contextmanager
from datetime import datetime, timezone
import time

from flask import g, has_app_context
from utils.performance import Profile, background_profile


class Metrics(Profile):
    def __init__(self):
        super().__init__()
        self.http_seconds = 0
        self.http_requests = 0
        self.wait_seconds = 0
        self.retries = 0
        self.first_http_at = None

    def timed_http(self, call):
        self.first_http_at = self.first_http_at or datetime.now(timezone.utc)
        self.http_requests += 1
        began = time.monotonic()
        try:
            return call()
        finally:
            self.http_seconds += time.monotonic() - began

    def waited(self, seconds):
        self.wait_seconds += seconds

    def update(self, fields, *, unset=None):
        update = {'$set': fields}
        if unset:
            update['$unset'] = unset
        counts = {'metrics.telegram_requests': self.http_requests,
                  'metrics.telegram_ms': round(self.http_seconds * 1000, 3),
                  'metrics.rate_wait_ms': round(self.wait_seconds * 1000, 3),
                  'metrics.mongo_ms': round(self.database_seconds * 1000, 3),
                  'metrics.mongo_commands': self.commands, 'metrics.retries': self.retries}
        if any(counts.values()):
            update['$inc'] = counts
        if self.first_http_at:
            update['$min'] = {'metrics.first_http_at': self.first_http_at}
        return update

    def reset(self):
        Metrics.__init__(self)


@contextmanager
def measure():
    metrics = Metrics()
    marker = background_profile.set(metrics)
    g.delivery_metrics = metrics
    try:
        yield metrics
    finally:
        background_profile.reset(marker)
        g.pop('delivery_metrics', None)


def update(fields, *, unset=None):
    metrics = getattr(g, 'delivery_metrics', None) if has_app_context() else None
    return metrics.update(fields, unset=unset) if metrics else {
        '$set': fields, **({'$unset': unset} if unset else {})}

def campaign_summary(db, job, parse_datetime, clock):
    """Aggregate one campaign without loading its recipient IDs into Python."""
    query = {"parent_id": job["job_id"]} if job["kind"] == "bulk" else {"job_id": job["job_id"]}
    fields = {'_id': '$status', 'total': {'$sum': 1},
              'accepted': {'$sum': {'$cond': [{'$ifNull': ['$acknowledged_at', False]}, 1, 0]}},
              'first': {'$min': '$acknowledged_at'}, 'last': {'$max': '$acknowledged_at'},
              'finished': {'$max': '$updated_at'}, 'first_http': {'$min': '$metrics.first_http_at'}}
    numeric = ('telegram_requests', 'telegram_ms', 'rate_wait_ms', 'mongo_ms', 'mongo_commands', 'retries')
    fields.update({key: {'$sum': '$metrics.' + key} for key in numeric})
    rows = list(db.delivery_jobs.aggregate([{'$match': query}, {'$group': fields}]))
    totals = {key: sum(row.get(key, 0) for row in rows) for key in numeric}
    states = {row['_id']: row['total'] for row in rows}
    total = sum(states.values())
    accepted = sum(row.get('accepted', 0) for row in rows)
    before_expansion = max(0, int(job.get('payload', {}).get('estimated_recipients', total)) - total) if job['status'] in {'queued', 'working'} and job['kind'] == 'bulk' else 0
    recording = max(0, accepted - states.get('done', 0))
    waiting = max(0, sum(states.get(state, 0) for state in ('queued', 'working', 'preparing')) - recording) + before_expansion
    def timestamp(key, combine, *fallbacks):
        values = [time for v in [*(r.get(key) for r in rows), *fallbacks] if (time := parse_datetime(v))]
        return combine(values) if values else None
    first, last = timestamp('first', min), timestamp('last', max)
    first_http = timestamp('first_http', min)
    if job['kind'] == 'bulk':
        prep = job.get('metrics') or {}
        for key in ('mongo_ms', 'mongo_commands'):
            totals[key] += prep.get(key, 0)
    start = parse_datetime(job.get('created_at'))
    end = clock() if waiting or recording else timestamp('finished', max, job.get('updated_at'), last)
    peak = list(db.delivery_jobs.aggregate([
        {'$match': {**query, 'ack_second': {'$exists': True}}},
        {'$group': {'_id': '$ack_second', 'sent': {'$sum': 1}}},
        {'$sort': {'sent': -1}}, {'$limit': 1},
    ]))
    span = (last - first).total_seconds() if first and last else 0
    return dict(totals, subscribers=total + before_expansion,
                sent=max(accepted, states.get('done', 0)), waiting=waiting, recording=recording,
                failed=states.get('failed', 0), review=states.get('review', 0), skipped=states.get('cancelled', 0),
                duration=max(0, (end - start).total_seconds()) if start and end else None,
                sending_duration=max(0, (last - first_http).total_seconds()) if last and first_http else None,
                preparation=max(0, (first_http - start).total_seconds()) if first_http and start else None,
                average=(accepted - 1) / span if accepted > 1 and span > 0 else None,
                peak=peak[0]['sent'] if peak else None)
