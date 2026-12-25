"""离线实测常驻 CLI、闲置回收、恢复历史和工具等待隔离。"""

import time
import unittest

import test_gateway
from gateway import start_gateway
from mock_model import start_mock
from test_gateway import TOOL, A, B, assistant, result, text_of, user


class WarmTests(unittest.TestCase):
    post = test_gateway.GatewayTests.post

    def setUp(self):
        mock = start_mock()
        self.addCleanup(mock.server_close)
        self.addCleanup(mock.shutdown)
        self.g = start_gateway(
            {A: "fake-a", B: "fake-b"},
            base_url=f"http://127.0.0.1:{mock.server_port}",
            port=0,
            tool_timeout=60,
        )
        self.addCleanup(self.g.server_close)
        self.addCleanup(self.g.shutdown)
        self.url = f"http://127.0.0.1:{self.g.server_port}/v1/messages"

    def slots(self):
        with self.g.lock:
            return {s.id: s for s in self.g.saved.values()}

    def say(self, history, prompt, **options):
        history.append(user(prompt))
        reply = self.post(history, **options)
        self.assertEqual(reply["stop_reason"], "end_turn")
        expected = "echo: " + prompt
        if prompt == "history?":
            expected = "\n".join(m["content"] for m in history if m["role"] == "user")
        self.assertEqual(text_of(reply), expected)
        history.append(assistant(reply))

    def check_retired(self, slot, proc):
        # 回收线程异步关闭 CLI。等待真实完成，不依靠固定延迟。
        with self.g.lock:
            cooling = slot.cooling
        if cooling is not None:
            cooling.result(timeout=10)
        self.assertIsNone(slot.terminal)
        self.assertIsNotNone(proc.poll())
        self.assertIn(slot.id, self.slots())

    def check_resumed(self, history, slot, proc, **options):
        self.say(history, "history?", **options)
        replacement = self.slots()[slot.id].terminal.process
        self.assertIsNotNone(proc.poll())
        self.assertNotEqual(proc.pid, replacement.pid)
        self.assertIsNone(replacement.poll())
        self.assertIn("--resume", replacement.args)
        self.assertEqual(
            replacement.args[replacement.args.index("--resume") + 1], slot.id
        )
        return replacement

    def test_continuous_36_turns(self):
        history = []
        self.say(history, "round-0")
        (slot,) = self.slots().values()
        pid = slot.terminal.process.pid
        for i in range(1, 36):
            with self.subTest(turn=i):
                self.say(history, "history?" if i == 35 else f"round-{i}")
                self.assertEqual(self.slots()[slot.id].terminal.process.pid, pid)

    def test_third_idle_slot_retires_oldest(self):
        history = []
        self.say(history, "first")
        (slot,) = self.slots().values()
        proc = slot.terminal.process
        self.say([], "second")
        self.assertIsNone(proc.poll())
        self.say([], "third")
        self.check_retired(slot, proc)
        self.assertEqual(sum(s.terminal is not None for s in self.slots().values()), 2)
        self.check_resumed(history, slot, proc)

    def test_expired_and_changed_budget_resume(self):
        history = []
        self.say(history, "remember-317")
        (slot,) = self.slots().values()
        proc = slot.terminal.process
        # 只移动进程回收时间，不影响会话有效期或工具截止时间。
        with self.g.lock:
            self.assertGreater(slot.warm_until, time.monotonic())
            slot.warm_until = time.monotonic() - 1
        self.g.service_actions()
        self.check_retired(slot, proc)
        resumed = self.check_resumed(history, slot, proc)
        self.check_resumed(history, slot, resumed, max_tokens=1024)

    def test_waiting_tools_survive_idle_trim_and_are_owner_bound(self):
        before = {}
        pending = {}
        for key in (A, B):
            messages = [user("lookup order 42")]
            reply = self.post(messages, key=key, tools=[TOOL])
            self.assertEqual(reply["stop_reason"], "tool_use")
            (call,) = [b for b in reply["content"] if b["type"] == "tool_use"]
            slots = self.slots()
            (new_id,) = slots.keys() - before.keys()
            slot = slots[new_id]
            pending[key] = (
                slot,
                slot.terminal.process,
                [*messages, assistant(reply)],
                call["id"],
            )
            before = slots
        self.assertNotEqual(pending[A][3], pending[B][3])
        with self.g.lock:
            for slot, *_ in pending.values():
                slot.warm_until = time.monotonic() - 1
        for i in range(3):
            self.say([], f"independent-{i}")
        self.g.service_actions()
        for slot, proc, *_ in pending.values():
            self.assertIsNone(slot.cooling)
            self.assertIsNone(proc.poll())
            self.assertEqual(slot.terminal.process.pid, proc.pid)
        _, _, history, call_id = pending[A]
        self.post([*history, result(call_id, "wrong")], key=B, tools=[TOOL], status=409)
        for key, value in ((B, "private-B"), (A, "private-A")):
            slot, proc, history, call_id = pending[key]
            final = self.post([*history, result(call_id, value)], key=key, tools=[TOOL])
            self.assertEqual(text_of(final), "result: " + value)
            self.assertEqual(self.slots()[slot.id].terminal.process.pid, proc.pid)


if __name__ == "__main__":
    unittest.main(verbosity=2)
