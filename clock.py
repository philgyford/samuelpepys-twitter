#!/usr/bin/env python
import logging

from apscheduler.schedulers.background import BackgroundScheduler

import poster

logging.basicConfig()
scheduler = BackgroundScheduler()


@scheduler.scheduled_job("interval", minutes=1, max_instances=1, coalesce=True)
def timed_job():
    # Yes, this should add this stuff to a queue, rather than running it
    # directly. It doesn't.
    p = poster.Poster()
    try:
        p.start()
    finally:
        # Each run makes its own Poster, and so its own Redis connection.
        # Close it rather than leaving it open until we next run.
        # See issue #4.
        p.close()


scheduler.start()

while True:
    pass
