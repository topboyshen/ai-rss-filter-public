bind = "unix:/io/events.sock"
workers = 1
worker_class = "gthread"
threads = 4
timeout = 35
umask = 0o077
accesslog = None
errorlog = "-"
limit_request_line = 2048
limit_request_fields = 12
worker_tmp_dir = "/tmp"


def post_worker_init(worker):
    from public_events import DB, authorize
    from wal_keeper import WalKeeper

    worker.public_wal_keeper = WalKeeper(DB, authorize)
    worker.public_wal_keeper.start()


def worker_exit(server, worker):
    keeper = getattr(worker, "public_wal_keeper", None)
    if keeper is not None:
        keeper.stop()
