"""Parallel handoffs using real history reservations, without an HTTP server or CLI."""

import copy
import hashlib
import unittest
from concurrent.futures import ThreadPoolExecutor
from itertools import permutations
from unittest.mock import Mock, patch

import gateway
from gateway import Failure, history_key
from schema import digest, json_chunks
from test_gateway import TOOL, assistant, result, user
from test_media import IMAGE
from test_recovery import DISCOVERED, SEARCH, OfflineHistoryCase, reference
from test_tool_delta import add, marker, remove


A, B, C, D, E = ("toolu_" + c * 32 for c in "abcde")


class HistoryDigestTests(unittest.TestCase):
    def test_only_an_exact_leading_parallel_batch_can_be_reordered(self):
        one = result(A, "one")["content"][0]
        two = result(B, "two")["content"][0]
        note = {"type": "text", "text": "unchanged"}
        raw = user([two, one, note, IMAGE])
        ordered = gateway._ordered_results(raw, [A, B])
        self.assertEqual(ordered, user([one, two, note, IMAGE]))
        self.assertEqual(raw, user([two, one, note, IMAGE]))
        for parts, expected in (
            ([one, note], [A]),
            ([one, note, two], [A, B]),
            ([two, one, two], [A, B]),
            ([two, two, note], [A, B]),
            ([one, two, note], [A, C]),
            ([one, two, {"type": "document"}], [A, B]),
            ([one, dict(two, tool_use_id="old"), note], [A, "old"]),
        ):
            self.assertIsNone(gateway._ordered_results(user(parts), expected))

    def test_short_plain_text_encodes_the_exact_v1_bytes(self):
        for text in ("", 'a"\\\n\t\x00', "汉字💬e\u0301", "💬" * 4096):
            for role, previous in (("user", ""), ("assistant", "a" * 64)):
                msg = {"role": role, "content": [{"type": "text", "text": text}]}
                original = [previous, msg]
                encoded = b"".join(json_chunks(original, canonical=True))
                with patch("gateway.hashlib", wraps=hashlib) as hashes:
                    self.assertEqual(history_key([msg], previous), digest(original))
                    hashes.sha256.assert_called_once_with(encoded)

    def test_large_extra_or_structured_content_stays_streaming(self):
        text = {"type": "text", "text": "ok"}
        for msg in (
            user([dict(text, text="x" * 4097)]),
            user([dict(text, citations=[{"source": "synthetic"}])]),
            user([text, text]),
            result(A, "response"),
            dict(user([text]), extra=True),
        ):
            with patch("gateway.hashlib", wraps=hashlib) as hashes:
                self.assertEqual(history_key([msg]), digest(["", msg]))
                hashes.sha256.assert_not_called()

    def test_branch_matches_complete_chains_and_hashes_shared_text_once(self):
        def calls(ids):
            return {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "name": "lookup", "input": {}, "id": k}
                    for k in ids
                ],
            }

        def returned(ids):
            return user([result(k, "result-" + k[-1])["content"][0] for k in ids])

        first = user([{"type": "text", "text": "x" * 4097}])
        last = calls([E])
        last["content"].insert(
            0, {"type": "thinking", "thinking": "", "signature": "signed"}
        )
        for ids in permutations((A, B, C)):
            messages = [
                first,
                calls([A, B, C]),
                returned(ids),
                calls([D, E]),
                returned([E, D]),
                last,
            ]
            expected = list(messages)
            expected[2] = returned([A, B, C])
            expected[4] = returned([D, E])
            with patch(
                "gateway._message_digest",
                side_effect=lambda prev, msg: digest([prev, msg]),
            ):
                original = (
                    history_key(messages),
                    history_key(messages, visible=True),
                    history_key(expected),
                )
            with patch("gateway._message_digest", wraps=gateway._message_digest) as h:
                self.assertEqual(gateway._ordered_history(messages), original)
                # Public history uses a separate stripped copy of this block.
                self.assertEqual(sum(c.args[1] is first for c in h.call_args_list), 1)
            self.assertEqual(messages[2], returned(ids))


class ReorderedTools(OfflineHistoryCase):
    def request(self, messages, label="same", **options):
        req = self.messages_request(messages, **options)
        req.affinity = digest(label) if label else None
        return req

    def publish(self, slot, req, ids, *, signed=False, search=None):
        slot.pending = dict.fromkeys(ids)
        blocks = self.reply(1)["content"][:1] if signed else []
        blocks.extend(
            {
                "type": "tool_use",
                "id": key,
                "name": "ToolSearch" if key == search else TOOL["name"],
                "input": {"query": "fixture"} if key == search else {"id": key[-1]},
            }
            for key in ids
        )
        reply = {"content": blocks} if ids else self.reply(2, signed=False)
        self.g.keep(slot, req, reply)
        return assistant(reply)

    def waiting(
        self,
        *,
        first=(A, B),
        second=(C,),
        label="same",
        signed=False,
        tail=(),
        search=None,
    ):
        history = [user("parallel")]
        catalog = [TOOL, SEARCH] if search else [TOOL]
        req = self.request(history, label, tools=catalog)
        slot = self.g.claim(self.owner, req)
        slot.terminal = Mock()
        slot.terminal.process.poll.return_value = None
        slot.warm_until = float("inf")
        slot.events = Mock()
        history.append(self.publish(slot, req, first, signed=signed))
        history.extend(result(k, "result-" + k[-1]) for k in reversed(first))
        history.extend(tail)
        req = self.request(history, label, tools=catalog)
        self.assertIs(self.g.claim(self.owner, req, slot.id), slot)
        self.assertEqual(list(req.live_results), list(reversed(first)))
        history.append(self.publish(slot, req, second, signed=signed, search=search))
        # The persisted v1 chain always represents the verbatim client order.
        original = self.request(history + [user("x")], tools=catalog)
        self.assertEqual(slot.prefix, history_key(original.messages[:-1]))
        history[2:4] = reversed(history[2:4])
        return slot, history

    def reject(self, req, identity=None, *, owner=None):
        with self.assertRaises(Failure) as exc:
            self.g.claim(owner or self.owner, req, identity)
        self.assertEqual(exc.exception.code, 409)

    def test_unchanged_reminder_question_and_image_tail_can_follow_reordered_receipts(
        self,
    ):
        note = marker({"type": "text", "text": "fixture reminder"})
        question = user([{"type": "text", "text": "follow-up"}, IMAGE])
        for explicit, tail in (
            (False, [note]),
            (True, [question]),
            (False, [question, note]),
        ):
            with self.subTest(explicit=explicit, tail=len(tail)):
                slot, history = self.waiting(tail=tail, signed=True)
                history.append(result(C, "third"))
                sid = slot.id if explicit else None
                before = copy.deepcopy(history)
                req = self.request(history)
                self.assertIs(self.g.claim(self.owner, req, sid), slot)
                self.assertFalse(req.import_history)
                self.assertEqual(history, before)
                self.assertEqual(list(req.live_results), [C])
                answer = self.publish(slot, req, ())
                self.reject(self.request(history), sid)
                follow = self.request([*history, answer, user("again")])
                self.assertIs(self.g.claim(self.owner, follow, sid), slot)
                self.assertFalse(follow.import_history)
                self.publish(slot, follow, ())

    def test_no_tail_change_or_malformed_receipt_can_use_the_alternate_history(self):
        text = {"type": "text", "text": "follow-up"}
        note = marker({"type": "text", "text": "reminder"})
        slot, history = self.waiting(tail=[user([text, IMAGE]), note], signed=True)
        history.append(result(C, "third"))
        candidates = [
            [*history[:4], *history[5:]],
            [*history[:5], *history[6:]],
            [*history[:4], user([IMAGE, text]), *history[5:]],
            [*history[:4], user("different"), *history[5:]],
            [*history[:5], marker({"type": "text", "text": "edited"}), *history[6:]],
            [*history[:4], result(B, "duplicate"), *history[4:]],
            [*history[:3], *history[4:]],
        ]
        for sid in (None, slot.id):
            for alternate in candidates:
                self.reject(self.request(alternate), sid)
        self.assertEqual(slot.pending, {C: None})
        self.assertIs(self.g.claim(self.owner, self.request(history)), slot)

    def test_toolsearch_after_parallel_results_matches_with_or_without_session_id(self):
        catalog = [TOOL, SEARCH, DISCOVERED]
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                slot, history = self.waiting(search=C, signed=True)
                history.append(result(C, [reference(DISCOVERED["name"])]))
                if explicit:
                    history.append(marker(add(DISCOVERED)))
                sid = slot.id if explicit else None
                req = self.request(history, tools=catalog)
                target = copy.deepcopy(req.messages)
                self.assertNotEqual(req.profile, slot.profile)
                self.assertIs(self.g.claim(self.owner, req, sid), slot)
                self.assertEqual(req.messages, target)
                self.assertTrue(req.refresh_tools)
                self.assertEqual(slot.loaded_tools, {DISCOVERED["name"]})
                self.assertEqual(list(req.live_results), [C])
                answer = self.publish(slot, req, ())
                self.reject(self.request(history, tools=catalog), sid)
                follow = self.request([*history, answer, user("more")], tools=catalog)
                self.assertIs(self.g.claim(self.owner, follow, sid), slot)
                self.assertFalse(follow.import_history)
                self.publish(slot, follow, ())

    def test_reordered_search_never_authorizes_other_calls_catalogs_or_owners(self):
        note = marker({"type": "text", "text": "same reminder"})
        slot, base = self.waiting(second=(C, D), search=C, tail=[note], signed=True)
        found = result(C, [reference(DISCOVERED["name"])])
        history = [*base, found, result(D, "ok")]
        catalog = [TOOL, SEARCH, DISCOVERED]

        def expanded(messages=history, **options):
            options.setdefault("tools", catalog)
            return self.request(messages, **options)

        extra = dict(DISCOVERED, name="mcp__client__unselected")
        wrong_search = [result(C, "wrong"), result(D, [reference(DISCOVERED["name"])])]
        with self.assertRaisesRegex(ValueError, "successful ToolSearch"):
            expanded([*base, *wrong_search])
        for sid in (None, slot.id):
            self.reject(expanded(), sid, owner=digest("other"))
            for opts in [
                {"label": "another"},
                {"system": "changed"},
                {"max_tokens": 3000},
                {"model": "sonnet"},
                {"tools": [*catalog, extra]},
                {"tools": [TOOL, SEARCH, dict(DISCOVERED, defer_loading=False)]},
                {"tools": [dict(TOOL, description="changed"), SEARCH, DISCOVERED]},
            ]:
                self.reject(expanded(**opts), sid)
            for field, value in (
                ("scope_digest", "changed"),
                ("path", "/v1/responses"),
            ):
                req = expanded()
                setattr(req, field, value)
                self.reject(req, sid)
            with patch.object(self.g, "login_epoch", self.g.login_epoch + 1):
                self.reject(expanded(), sid)
            self.reject(expanded([*base, found]), sid)
            self.reject(expanded([*base, found, result(E, "unknown")]), sid)
            self.reject(expanded(wrong_search), sid)
            for index, change in (
                (1, {"signature": "wrong"}),
                (2, {"is_error": True}),
                (2, {"tool_use_id": E}),
                (3, {"content": "changed"}),
                (4, {"text": "changed"}),
                (5, {"signature": "wrong"}),
            ):
                changed = copy.deepcopy(history)
                changed[index]["content"][0].update(change)
                self.reject(expanded(changed), sid)
            for index in (1, 5):
                changed = copy.deepcopy(history)
                changed[index]["content"][1]["input"] = {"id": "changed"}
                self.reject(expanded(changed), sid)
        with self.assertRaisesRegex(ValueError, "declared tool"):
            expanded([*history, marker(remove(DISCOVERED["name"]))])
        self.assertEqual(slot.pending, {C: None, D: None})
        self.assertFalse(slot.loaded_tools)
        self.assertIs(self.g.claim(self.owner, expanded()), slot)

    def test_duplicate_search_histories_require_the_correct_explicit_session(self):
        first, history = self.waiting(search=C, tail=[user("first")])
        second, _ = self.waiting(search=C, tail=[user("first")])
        other, _ = self.waiting(search=C, tail=[user("another")])
        history.append(result(C, [reference(DISCOVERED["name"])]))
        tools = [TOOL, SEARCH, DISCOVERED]
        for sid in (None, other.id):
            self.reject(self.request(history, tools=tools), sid)
        req = self.request(history, tools=tools)
        self.assertIs(self.g.claim(self.owner, req, first.id), first)
        for slot in (second, other):
            self.assertEqual(slot.phase, "waiting_tool")
            self.assertFalse(slot.loaded_tools)

    def test_reordered_search_rejects_expired_and_interrupted_processes(self):
        for expired in (True, False):
            slot, history = self.waiting(search=C)
            history.append(result(C, [reference(DISCOVERED["name"])]))
            if expired:
                slot.deadline = 0
            else:
                slot.terminal.process.poll.return_value = 1
            for sid in (None, slot.id):
                self.reject(
                    self.request(history, tools=[TOOL, SEARCH, DISCOVERED]), sid
                )
                self.assertNotIn(slot.id, self.g.saved)

    def test_next_result_claims_the_original_process_and_advances_client_history(self):
        for explicit, first in ((False, (A, B)), (True, (B, A))):
            with self.subTest(explicit=explicit):
                slot, history = self.waiting(first=first, label=None)
                history.append(result(C, "third"))
                req = self.request(history, label=None)
                before = copy.deepcopy(req.messages)
                sid = slot.id if explicit else None
                self.assertIs(self.g.claim(self.owner, req, sid), slot)
                self.assertEqual(req.messages, before)
                self.assertEqual(list(req.live_results), [C])
                self.assertFalse(req.import_history)
                self.reject(self.request(history, label=None), sid)
                answer = self.publish(slot, req, ())
                self.reject(self.request(history, label=None), sid)
                follow = self.request([*history, answer, user("continue")], label=None)
                self.assertIs(self.g.claim(self.owner, follow, sid), slot)
                self.assertFalse(follow.import_history)
                self.publish(slot, follow, ())

    def test_multiple_batches_and_incremental_middle_handoff(self):
        slot, history = self.waiting(second=(C, D))
        replies = [result(D, "fourth"), result(C, "third")]
        req = self.request(replies)
        self.assertIs(self.g.claim(self.owner, req, slot.id), slot)
        self.assertEqual(list(req.live_results), [D, C])
        history.extend(reversed(replies))
        history.append(self.publish(slot, req, (E,)))
        req = self.request([*history, result(E, "last")])
        self.assertIs(self.g.claim(self.owner, req), slot)
        self.assertEqual(list(req.live_results), [E])

    def test_prior_permutation_never_degrades_a_current_batch_to_partial(self):
        slot, history = self.waiting(first=(A, B, E), second=(C, D))
        for sid in (None, slot.id):
            self.reject(self.request([*history, result(C, "first")]), sid)
            self.reject(
                self.request([*history, result(C, "first"), result(A, "old")]), sid
            )
        req = self.request([*history, result(D, "second"), result(C, "first")])
        self.assertIs(self.g.claim(self.owner, req), slot)
        self.assertEqual(list(req.live_results), [D, C])

    def test_latest_signature_still_matches_after_prior_thoughts_are_omitted(self):
        slot, history = self.waiting(signed=True)
        history[1]["content"].pop(0)
        history.append(result(C, "ok"))
        edited = copy.deepcopy(history)
        edited[4]["content"][0]["signature"] = "not-the-last-signature"
        self.reject(self.request(edited))
        self.assertIs(self.g.claim(self.owner, self.request(history)), slot)

    def test_duplicate_matching_histories_require_an_explicit_session(self):
        first, history = self.waiting()
        second, _ = self.waiting()
        history.append(result(C, "ok"))
        self.reject(self.request(history))
        self.assertIs(self.g.claim(self.owner, self.request(history), first.id), first)
        self.assertEqual(second.phase, "waiting_tool")

    def test_no_cross_session_or_changes_to_settings_or_delivery(self):
        slot, history = self.waiting()
        other, _ = self.waiting(first=(D, E), second=(B,))
        history.append(result(C, "ok"))
        self.reject(self.request(history), other.id)
        for sid in (None, slot.id):
            self.reject(self.request(history), sid, owner=digest("other-owner"))
            self.reject(self.request(history, label="different"), sid)
            self.reject(self.request(history, model="sonnet"), sid)
            self.reject(self.request(history, system="changed"), sid)
            self.reject(self.request(history, tools=[]), sid)
            self.reject(self.request(history, max_tokens=512), sid)
            self.reject(self.request([*history[:-1], result(B, "ok")]), sid)
            for name, value in (("scope_digest", "other"), ("path", "/v1/responses")):
                req = self.request(history)
                setattr(req, name, value)
                self.reject(req, sid)
            with patch.object(self.g, "login_epoch", self.g.login_epoch + 1):
                self.reject(self.request(history), sid)
        self.assertEqual(other.phase, "waiting_tool")
        self.assertIs(self.g.claim(self.owner, self.request(history)), slot)

    def test_results_and_assistant_blocks_are_not_interchangeable(self):
        slot, history = self.waiting(signed=True)
        history.append(result(C, "ok"))
        for change in (
            {"is_error": True},
            {"content": "changed"},
            {"tool_use_id": E},
            {"tool_use_id": B},
            {"tool_use_id": "bad"},
        ):
            altered = copy.deepcopy(history)
            altered[2]["content"][0].update(change)
            self.reject(self.request(altered))
        self.reject(self.request(history[:2] + history[3:]))
        self.reject(self.request([*history[:3], user("extra"), *history[3:]]))
        for index in (1, 4):
            altered = copy.deepcopy(history)
            altered[index]["content"][0]["signature"] = "changed"
            self.reject(self.request(altered))
        altered = copy.deepcopy(history)
        altered[1]["content"].reverse()
        self.reject(self.request(altered))
        self.assertEqual(slot.phase, "waiting_tool")
        self.assertIs(self.g.claim(self.owner, self.request(history)), slot)

    def test_simultaneous_copies_commit_once_and_cannot_replay_after_restart(self):
        slot, history = self.waiting()
        history.append(result(C, "ok"))
        self.assert_one_shot(slot, history)

    def test_reordered_search_with_tail_is_one_shot_even_after_restart(self):
        slot, history = self.waiting(
            search=C, signed=True, tail=[user("same follow-up")]
        )
        history.extend(
            [result(C, [reference(DISCOVERED["name"])]), marker(add(DISCOVERED))]
        )
        self.assert_one_shot(slot, history, tools=[TOOL, SEARCH, DISCOVERED])

    def assert_one_shot(self, slot, history, **options):
        def claim(index):
            req = self.request(history, **options)
            try:
                self.assertIs(
                    self.g.claim(self.owner, req, slot.id if index % 2 else None), slot
                )
                return req
            except Failure as exc:
                self.assertEqual(exc.code, 409)
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            winners = [v for v in pool.map(claim, range(8)) if v]
        self.assertEqual(len(winners), 1)
        self.publish(slot, winners[0], ())
        self.restart()
        for sid in (None, slot.id):
            self.reject(self.request(history, **options), sid)

    def remapped(self, ids=(A, B), wire=("call_alpha", "call_beta"), *, label="same"):
        start = [user("parallel")]
        req = self.request(start, label)
        slot = self.g.claim(self.owner, req)
        slot.terminal = Mock()
        slot.terminal.process.poll.return_value = None
        slot.events = Mock()
        slot.warm_until = float("inf")
        msg = self.publish(slot, req, ids, signed=True)
        for item, key in zip(msg["content"][1:], wire, strict=True):
            item["id"] = key
        return slot, [
            *start,
            msg,
            *(result(key, "receipt-" + key) for key in reversed(wire)),
        ]

    def test_synchronous_rekey_uses_wire_history_and_original_delivery_ids(self):
        for mode in ("label", "explicit"):
            with self.subTest(mode=mode):
                slot, history = self.remapped(label=mode)
                original = copy.deepcopy(history)
                req = self.request(history, mode)
                sid = slot.id if mode == "explicit" else None
                self.assertIs(self.g.claim(self.owner, req, sid), slot)
                self.assertEqual(list(req.live_results), [B, A])
                for key, suffix in ((A, "alpha"), (B, "beta")):
                    self.assertEqual(
                        req.live_results[key]["content"][0]["text"],
                        "receipt-call_" + suffix,
                    )
                self.assertEqual(history, original)
                reply = self.publish(slot, req, ())
                self.reject(self.request(history, mode), sid)
                follow = self.request([*history, reply, user("next")], mode)
                self.assertIs(self.g.claim(self.owner, follow, sid), slot)
                self.publish(slot, follow, ())

    def test_rekey_has_one_winner_and_cannot_replay_after_restart(self):
        slot, history = self.remapped()
        self.assert_one_shot(slot, history)

    def test_rekey_duplicate_cannot_bind_a_later_identical_request_after_restart(self):
        original, history = self.remapped()
        req = self.request(history)
        self.assertIs(self.g.claim(self.owner, req), original)
        self.publish(original, req, ())
        self.restart()
        later, redelivery = self.remapped(
            ("toolu_" + "9" * 31 + "a", "toolu_" + "8" * 31 + "b")
        )
        self.assertEqual(redelivery, history)
        self.reject(self.request(redelivery))
        self.reject(self.request(redelivery), later.id)
        self.assertEqual(later.phase, "waiting_tool")
        self.assertNotEqual(later.id, original.id)

    def test_rekey_snapshot_is_revalidated_at_admission(self):
        slot, history = self.remapped()
        read = self.g._rekey_results

        def stale(*args):
            result = read(*args)
            self.assertIsNotNone(result)
            self.g.login_epoch += 1
            return result

        with patch.object(self.g, "_rekey_results", side_effect=stale):
            self.reject(self.request(history))
        self.assertEqual(slot.phase, "waiting_tool")
        self.assertEqual(set(slot.pending), {A, B})

    def test_rekey_will_not_change_native_ids_or_guess_identical_calls(self):
        ids = (A, "toolu_" + "f" * 31 + "a")
        slot, history = self.remapped(ids)
        self.reject(self.request(history), slot.id)
        self.assertEqual(slot.phase, "waiting_tool")
        other, native = self.remapped((B,), (C,), label="other")
        self.reject(self.request(native, "other"), other.id)
        self.assertEqual(other.phase, "waiting_tool")

    def test_late_alias_cannot_move_to_a_surviving_identical_batch(self):
        first, history = self.remapped()
        other, repeated = self.remapped(
            ("toolu_" + "1" * 31 + "a", "toolu_" + "2" * 31 + "b")
        )
        self.assertEqual(history, repeated)
        self.g._retire(first, "tool_timeout")
        self.reject(self.request(history))
        self.assertEqual(other.phase, "waiting_tool")
        self.assertIs(self.g.claim(self.owner, self.request(repeated), other.id), other)

    def test_interrupted_alias_before_restart_still_requires_explicit_identity(self):
        _, history = self.remapped()
        self.restart()
        other, repeated = self.remapped(
            ("toolu_" + "1" * 31 + "a", "toolu_" + "2" * 31 + "b")
        )
        self.assertEqual(history, repeated)
        self.reject(self.request(history))
        self.assertIs(self.g.claim(self.owner, self.request(repeated), other.id), other)

    def test_renamed_delivery_hashes_the_long_prefix_only_once(self):
        large = user("long-" * 30000)
        req = self.request([large])
        slot = self.g.claim(self.owner, req)
        slot.terminal = Mock()
        slot.terminal.process.poll.return_value = None
        slot.events = Mock()
        slot.warm_until = float("inf")
        msg = self.publish(slot, req, (A,))
        msg["content"][0]["id"] = "call_renamed"
        follow = self.request([large, msg, result("call_renamed", "ok")])
        with patch("gateway._message_digest", wraps=gateway._message_digest) as h:
            self.assertIs(self.g.claim(self.owner, follow), slot)
        self.assertEqual(
            sum(c.args[1] is follow.messages[0] for c in h.call_args_list), 1
        )

    def test_rekey_invalid_batch_never_claims_a_waiter(self):
        slot, history = self.remapped()
        self.reject(self.request(history, "wrong"))
        self.reject(self.request(history), owner="other")
        self.reject(self.request(history, None))
        self.reject(self.request(history, system="changed"))
        self.reject(self.request(history, max_tokens=777))
        self.reject(self.request(history[:-1]))
        for key in (
            "text",
            "order",
            "business",
            "name",
            "signature",
            "one-sided",
            "original",
        ):
            altered = copy.deepcopy(history)
            calls = altered[1]["content"]
            if key == "text":
                altered[0] = user("other")
            elif key == "order":
                calls[1:] = reversed(calls[1:])
            elif key == "business":
                calls[1]["input"]["cache_control"] = {"type": "ephemeral"}
            elif key == "name":
                calls[-1]["name"] = "other"
            elif key == "signature":
                calls[0]["signature"] = "changed"
            elif key == "one-sided":
                calls[1]["id"] = "call_other"
            else:
                calls[1]["id"] = altered[-1]["content"][0]["tool_use_id"] = C
            self.reject(self.request(altered), slot.id)
        self.assertEqual(slot.phase, "waiting_tool")
        self.assertIs(self.g.claim(self.owner, self.request(history)), slot)

    def test_rekey_ambiguous_and_retired_matches_fail_closed(self):
        a, history = self.remapped()
        b, _ = self.remapped((C, D))
        self.reject(self.request(history))
        self.assertEqual((a.phase, b.phase), ("waiting_tool", "waiting_tool"))
        with patch.object(a, "deadline", 0):
            self.reject(self.request(history), a.id)
        with patch.object(self.g, "login_epoch", self.g.login_epoch + 1):
            self.reject(self.request(history), a.id)
        self.restart()
        self.reject(self.request(history))
        self.reject(self.request(history), a.id)

    def test_rekey_never_guesses_without_a_label_or_explicit_session(self):
        slot, history = self.remapped(label=None)
        self.reject(self.request(history, None))
        self.assertIs(
            self.g.claim(self.owner, self.request(history, None), slot.id), slot
        )

    def test_stale_interrupted_and_non_native_ids_never_gain_an_alias(self):
        slot, history = self.waiting(first=("one", "two"))
        self.reject(self.request([*history, result(C, "ok")]))
        self.assertEqual(slot.phase, "waiting_tool")
        slot, history = self.waiting(first=(D, E), second=(B,))
        history.append(result(B, "ok"))
        with patch.object(slot, "deadline", 0):
            self.reject(self.request(history))
        slot.terminal.process.poll.return_value = 1
        self.reject(self.request(history))
        self.restart()
        self.reject(self.request(history))
