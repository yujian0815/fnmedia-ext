"""Exercise the real search-to-wall progress handoff with a delayed source."""
import asyncio
import threading
import unittest
from unittest.mock import patch

from tests.test_search_pipeline_p0 import _aggregate_state, _source, _title, appmod, providers


class ColdFolderProgressTests(unittest.IsolatedAsyncioTestCase):
    async def test_progress_precedes_slow_source_and_final_keeps_it(self):
        sources = [_source(f"cold{i}") for i in range(4)]
        finish = asyncio.Event()
        ready = asyncio.Event()
        out = {}

        async def search(keyword, selected, *, progress, **kwargs):
            providers._search_progress_init(progress, selected)
            for src in selected[:3]:
                providers._search_progress_done(progress, src, [_title(src, src["id"])])
            ready.set()
            await finish.wait()
            providers._search_progress_done(progress, selected[3], [_title(selected[3], "last")])

        with (_aggregate_state(sources, final_wait=2),
              patch.object(providers, "search_all", side_effect=search),
              patch.object(appmod, "_persist_search_briefs")):
            task = asyncio.create_task(appmod._aggregate_folder_briefs(
                "Movie", 20, wait_complete=True, include_t4=False,
                soft_timeout=2, progress_out=out))
            try:
                await asyncio.wait_for(ready.wait(), 1)
                for _ in range(30):
                    if out.get("briefs"):
                        break
                    await asyncio.sleep(0.01)
                self.assertFalse(task.done())
                self.assertEqual(appmod._folder_line_count(out.get("briefs", [])), 3)
                self.assertEqual(len(out["source_status"]), 3)
            finally:
                finish.set()
                result = await task
            self.assertTrue(result["complete"])
            self.assertNotIn("briefs", out)
            self.assertEqual(appmod._folder_line_count(result), 4)

    async def test_cancel_one_view_preserves_shared_search(self):
        sources = [_source("quick"), _source("slow")]
        start = asyncio.Event()
        finish = asyncio.Event()

        async def search(keyword, selected, *, progress, **kwargs):
            providers._search_progress_init(progress, selected)
            await start.wait()
            providers._search_progress_done(progress, selected[0], [_title(selected[0], "hit")])
            await finish.wait()
            providers._search_progress_done(progress, selected[1], [])

        real_wait = asyncio.wait

        async def check_signal(futures, **kwargs):
            self.assertEqual(kwargs.get("return_when"), asyncio.FIRST_COMPLETED)
            return await real_wait(futures, **kwargs)

        with (_aggregate_state(sources, final_wait=2) as state,
              patch.object(asyncio, "wait", new=check_signal),
              patch.object(providers, "search_all", side_effect=search),
              patch.object(appmod, "_persist_search_briefs")):
            calls = [asyncio.create_task(appmod._aggregate_briefs("Movie", fast_only=True))
                     for _ in range(2)]
            await asyncio.sleep(0)
            producer, = state.inflight.values()
            progress, = state.progress.values()
            try:
                calls[0].cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await calls[0]
                self.assertEqual(len(progress["_first_row_waiters"]), 1)
                start.set()
                result = await asyncio.wait_for(calls[1], 1)
                self.assertTrue(result["partial"])
                self.assertFalse(producer.done())
                self.assertNotIn("_first_row_waiters", progress)
            finally:
                start.set()
                finish.set()
                await producer

    async def test_folder_full_job_skips_first_screen_recommit(self):
        sources = [_source("quick"), _source("slow")]
        finish = asyncio.Event()

        async def search(keyword, selected, *, progress, **kwargs):
            providers._search_progress_init(progress, selected)
            providers._search_progress_done(progress, selected[0], [_title(selected[0], "hit")])
            await finish.wait()
            providers._search_progress_done(progress, selected[1], [])

        calls = []

        def persist(*args, **kwargs):
            calls.append(kwargs.get("complete"))

        out = {}
        with (_aggregate_state(sources, final_wait=1),
              patch.object(providers, "search_all", side_effect=search),
              patch.object(appmod, "_persist_search_briefs", side_effect=persist)):
            result = await appmod._aggregate_briefs(
                "Movie", 20, include_t4=False, wait_complete=True,
                soft_timeout=0.05, progress_out=out,
                persist_first_screen=False)
            self.assertTrue(result["items"])
            self.assertEqual(calls, [])
            finish.set()
            producer, = asyncio.all_tasks() - {asyncio.current_task()}
            await producer
            self.assertEqual(len(calls), 1)

    async def test_first_screen_persist_runs_off_event_loop(self):
        sources = [_source("quick"), _source("slow")]
        finish = asyncio.Event()

        async def search(keyword, selected, *, progress, **kwargs):
            providers._search_progress_init(progress, selected)
            providers._search_progress_done(progress, selected[0],
                                            [_title(selected[0], "hit")])
            await finish.wait()
            providers._search_progress_done(progress, selected[1], [])

        started = threading.Event()
        release = threading.Event()

        def persist(*args, **kwargs):
            started.set()
            release.wait(2)

        ticks = 0
        stop = False

        async def heartbeat():
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.01)

        with (_aggregate_state(sources, final_wait=1),
              patch.object(providers, "search_all", side_effect=search),
              patch.object(appmod, "_persist_search_serialized",
                           side_effect=persist)):
            task = asyncio.create_task(appmod._aggregate_briefs(
                "Movie", 20, include_t4=False, wait_complete=True,
                soft_timeout=0.05))
            ticker = asyncio.create_task(heartbeat())
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 1))
                await asyncio.sleep(0.06)
                self.assertGreaterEqual(ticks, 2,
                                        "persist blocked the event loop")
                release.set()
                result = await asyncio.wait_for(task, 1)
                self.assertTrue(result["items"])
            finally:
                stop = True
                release.set()
                ticker.cancel()
                await asyncio.gather(ticker, return_exceptions=True)
                finish.set()
                for producer in list(asyncio.all_tasks()):
                    if (producer is not asyncio.current_task()
                            and producer.get_name().startswith("fnmedia-search-")):
                        await producer
