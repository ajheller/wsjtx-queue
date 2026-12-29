import importlib.util
import unittest


@unittest.skipUnless(importlib.util.find_spec("textual"), "optional Textual UI")
class ScrollTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_preserves_scrolled_queue(self):
        import wsjtx_queue_textual as ui

        args = ui.parse_args(["--call", "W1AW/6", "--view", "queue", "--refresh", "60", "--demo"])
        args.wanted_calls = set()
        state = ui.make_state(args)
        for i in range(70):
            state.add_decode(ui.core.Decode("Test", True, 0, -5, 0.2, 1200, "~", f"W1AW/6 K1A{i:02} FN42"))
        app = ui.QueueTextualApp(args, state, None, None)
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            app.action_move_selection(50)
            await pilot.pause()
            table = app.query_one(ui.StationTable)
            offset = table.scroll_y
            self.assertGreater(offset, 0)
            selected = app.displayed_station
            for caller in state.callers.values():
                caller.last_seen -= 5
            selected.message = "Updated decode"
            for _ in range(3):
                app.tick()
                self.assertEqual(table.scroll_y, offset)
                await pilot.pause()
                self.assertEqual(table.scroll_y, offset)
                self.assertIs(app.displayed_station, selected)
            self.assertEqual(table.get_row_at(table.cursor_row)[-1], "Updated decode")
            del state.callers[selected.call]
            app.tick()
            self.assertEqual(table.row_count, 69)
            for view in ("worked", "tx", "both", "cqs", "queue"):
                app.view = view
                app.tick()
                app.tick()
                await pilot.pause()
            self.assertEqual(table.row_count, 69)
