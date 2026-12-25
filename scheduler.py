# -*- coding: utf-8 -*-
"""Unified background sync scheduler with event debouncing, single-flight lock,
periodic timer, and Qt signal marshaling (keeps Calibre UI responsive).
"""
import threading
import traceback
from typing import Callable, List, Optional

from qt.core import QObject, QTimer, pyqtSignal


class SyncScheduler(QObject):
    """Coordinates Calibre event bursts, manual runs, and periodic scans."""
    progress = pyqtSignal(str, int, int)
    finished = pyqtSignal(object, bool)   # (SyncSummary, quiet)
    failed = pyqtSignal(str, bool)        # (error_message, quiet)
    running_changed = pyqtSignal(bool)
    # Emitted from the worker thread, delivered on the scheduler's (GUI)
    # thread. QTimer.singleShot from a non-GUI thread is silently dropped.
    rerun_requested = pyqtSignal(object)  # None => full scan, else list[int]

    def __init__(
        self,
        parent: Optional[QObject],
        sync_runner: Callable,
        debounce_ms: int = 2000,
        job_manager=None,
        job_manager_getter=None,
    ):
        QObject.__init__(self, parent)
        self._sync_runner = sync_runner
        # Calibre's gui.job_manager JobManager (some old plugins say gui.jobs).
        # When present, each sync is submitted
        # as a normal Calibre ThreadedJob: it appears in the Jobs list/button
        # with a percentage, and killing it sets job.abort (our cancel_event).
        self._job_manager = job_manager
        self._job_manager_getter = job_manager_getter
        self._debounce_ms = max(400, int(debounce_ms))
        self._pending_ids = set()
        self._pending_full = False
        self._lock = threading.Lock()
        self._running = False
        self._cancel_event = threading.Event()
        self._queued_rerun = False
        self._queued_full = False
        self._queued_ids = set()
        self._worker_thread_id = None
        self.rerun_requested.connect(self._start_queued_rerun)

        self._debounce_timer = QTimer(self)
        self._debounce_timer.setSingleShot(True)
        self._debounce_timer.timeout.connect(self._flush_pending)

        self._periodic_timer = QTimer(self)
        self._periodic_timer.timeout.connect(self._on_periodic_tick)

    def is_running(self) -> bool:
        with self._lock:
            return self._running

    def is_worker_thread(self) -> bool:
        """True when called from the background thread currently running a sync."""
        return self._worker_thread_id == threading.get_ident()

    def _resolve_job_manager(self):
        """Find Calibre's JobManager lazily.

        Calibre 9 exposes it as ``gui.job_manager`` (some old plugins used
        ``gui.jobs``); it may not exist yet while genesis() runs, so resolve on
        first use and remember the result.
        """
        if self._job_manager is not None:
            return self._job_manager
        getter = self._job_manager_getter
        if getter is None:
            return None
        try:
            jm = getter()
        except Exception:
            jm = None
        if jm is not None:
            self._job_manager = jm
        return jm

    def configure(self, debounce_ms: int = 2000, scan_interval_minutes: int = 0):
        self._debounce_ms = max(400, int(debounce_ms))
        interval = max(0, int(scan_interval_minutes))
        if interval > 0:
            self._periodic_timer.start(interval * 60 * 1000)
        else:
            self._periodic_timer.stop()

    def stop(self):
        self._debounce_timer.stop()
        self._periodic_timer.stop()
        self.cancel()

    def cancel(self):
        self._cancel_event.set()

    def schedule_ids(self, ids: List[int], full_scan: bool = False):
        if full_scan:
            self._pending_full = True
        else:
            for x in ids:
                if x < 0:
                    self._pending_full = True
                else:
                    self._pending_ids.add(int(x))
        self._debounce_timer.start(self._debounce_ms)

    def _on_periodic_tick(self):
        if not self.is_running():
            self.start_sync(book_ids=None, quiet=True, force_full_scan=False)

    def _flush_pending(self):
        ids = list(self._pending_ids)
        full = self._pending_full
        self._pending_ids.clear()
        self._pending_full = False
        if not ids and not full:
            return
        self.start_sync(book_ids=None if full else ids, quiet=True, force_full_scan=False)

    def start_sync(
        self,
        book_ids: Optional[List[int]] = None,
        quiet: bool = False,
        force_full_scan: bool = False,
    ) -> bool:
        with self._lock:
            if self._running:
                self._queued_rerun = True
                if book_ids is None:
                    self._queued_full = True
                else:
                    for x in book_ids:
                        if int(x) < 0:
                            self._queued_full = True
                        else:
                            self._queued_ids.add(int(x))
                return False
            self._running = True
            self._cancel_event = threading.Event()
        self.running_changed.emit(True)

        job_manager = self._resolve_job_manager()
        if job_manager is not None:
            try:
                self._submit_calibre_job(book_ids, quiet, force_full_scan)
                return True
            except Exception:
                # Keep sync working even if this Calibre version's job API
                # differs: fall back to our own daemon thread.
                traceback.print_exc()
                self._job_manager = None
                self._job_manager_getter = None
                with self._lock:
                    self._cancel_event = threading.Event()

        cancel_evt = self._cancel_event

        def worker():
            self._run_once(book_ids, quiet, force_full_scan, cancel_evt,
                           notify=None, reraise=False)

        t = threading.Thread(target=worker, name='CloudFormatSyncWorker', daemon=True)
        t.start()
        return True

    def _run_once(self, book_ids, quiet, force_full_scan, cancel_evt,
                  notify=None, reraise=False):
        """Body of one sync, shared by Calibre jobs and the thread fallback."""
        self._worker_thread_id = threading.get_ident()

        def progress_cb(msg, cur, tot):
            if notify is not None:
                try:
                    if tot > 0:
                        fraction = 0.15 + 0.85 * (max(0, min(cur, tot)) / float(tot))
                    elif '本地' in msg:
                        fraction = 0.03
                    elif '云端' in msg:
                        fraction = 0.08
                    else:
                        fraction = 0.0
                    # Keep 100% for ThreadedJob finishing itself; 99% max while working.
                    notify((min(0.99, max(0.0, fraction)), str(msg)))
                except Exception:
                    pass
            self.progress.emit(msg, cur, tot)

        try:
            summary = self._sync_runner(
                book_ids=book_ids,
                force_full_scan=force_full_scan,
                cancel_event=cancel_evt,
                progress_cb=progress_cb,
            )
            self.finished.emit(summary, quiet)
        except Exception as exc:
            traceback.print_exc()
            self.failed.emit(str(exc), quiet)
            if reraise:
                raise
        finally:
            self._after_worker(cancel_evt)

    def _after_worker(self, cancel_evt):
        should_rerun = False
        rerun_full = False
        rerun_ids = []
        with self._lock:
            self._running = False
            self._worker_thread_id = None
            if self._queued_rerun:
                should_rerun = True
                rerun_full = self._queued_full
                rerun_ids = sorted(self._queued_ids)
                self._queued_rerun = False
                self._queued_full = False
                self._queued_ids.clear()
        self.running_changed.emit(False)
        if should_rerun and not cancel_evt.is_set():
            self.rerun_requested.emit(None if rerun_full else rerun_ids)

    def _submit_calibre_job(self, book_ids, quiet, force_full_scan):
        """Run this sync as a real Calibre ThreadedJob (Jobs list + progress)."""
        from calibre.gui2.jobs import ThreadedJob

        def job_func(notifications=None, abort=None, **kwargs):
            # Calibre's ThreadedJob injects notifications (Queue), abort
            # (threading.Event) and log as keyword arguments.
            return self._run_once(
                book_ids, quiet, force_full_scan,
                cancel_evt=abort,
                notify=notifications.put if notifications is not None else None,
                reraise=True,
            )

        job = ThreadedJob(
            'cloud_format_sync',
            'Cloud Format Sync · 同步电子书',
            job_func,
            (),
            {},
            lambda _job: None,
            max_concurrent_count=1,
            killable=True,
        )
        # Cancel button and Calibre's Jobs "kill" both set this same Event.
        self._cancel_event = job.abort
        self._job_manager.run_threaded_job(job)

    def _start_queued_rerun(self, book_ids):
        """GUI-thread slot for a rerun requested while another run was active."""
        if book_ids is not None and not book_ids:
            return
        self.start_sync(book_ids=book_ids, quiet=True)
