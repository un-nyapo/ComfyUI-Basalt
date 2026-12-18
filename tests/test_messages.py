import json
import unittest
from unittest.mock import patch

from basalt_bridge.integration.http import prepare_chat
from basalt_bridge.integration.images import EncodedImage, image_storage
from basalt_bridge.messages import Message, append_message, compose, validate_history, with_images
from basalt_bridge.types import BasaltError


def payload(history):
    return {"model": "sample", "messages": history, "stream": False, "seed": 1}


class MessagesTests(unittest.TestCase):
    def test_system_inheritance_and_independent_branches(self):
        original = (Message("system", "system"), Message("user", "question"), Message("assistant", "answer"))
        left = compose(original, "left", "follow-up")
        right = compose(original, "  ", "another")
        self.assertEqual([turn.text for turn in left], ["left", "question", "answer", "follow-up"])
        self.assertEqual([turn.text for turn in right], ["system", "question", "answer", "another"])
        self.assertIs(right[0], original[0])
        self.assertIs(left[2], original[2])
        self.assertEqual(original[0].text, "system")
        self.assertNotIn("question", repr(original))

    def test_pending_user_and_legacy_empty_user(self):
        pending = append_message(None, "user", "question", ())
        self.assertIs(compose(pending, "", ""), pending)
        for text, images, force in (("new", (), False), ("", (EncodedImage(b"a", 1),), False), ("", (), True)):
            with self.assertRaisesRegex(BasaltError, "already ends"):
                compose(pending, "", text, images, new_user=force)
        with self.assertRaisesRegex(BasaltError, "after the assistant"):
            compose((*pending, Message("assistant", "answer")), "", "")
        self.assertEqual(compose(None, "", ""), (Message("user", ""),))
        self.assertEqual(compose(None, "", "  "), (Message("user", "  "),))

    def test_manual_roles_and_blank_values(self):
        for role, text, images in (("system", " ", ()), ("assistant", "response", ()),
                                   ("user", "", ()), ("tool", "payload", ()),
                                   ("assistant", "response", (EncodedImage(b"a", 1),))):
            with self.subTest(role=role, text=text), self.assertRaises(BasaltError):
                append_message(None, role, text, images)
        turns = append_message(None, "user", "", (EncodedImage(b"a", 1),))
        turns = append_message(turns, "assistant", "reply", ())
        system = append_message(turns, "system", "one", ())
        changed = append_message(system, "system", "two", ())
        self.assertEqual([turn.role for turn in changed], ["system", "user", "assistant"])
        self.assertEqual(changed[0].text, "two")
        self.assertEqual(system[0].text, "one")

    def test_wire_keeps_history_images_and_text_order(self):
        first = EncodedImage(b"a", 1)
        next_image = EncodedImage(b"b", 1)
        base = (Message("system", "guide"), Message("user", "before", (first,)), Message("assistant", "<think>literal</think>"))
        turns = compose(base, "", "now", new_user=True)
        chat = prepare_chat(payload(turns), (next_image,), 1024, lambda: None)
        wire = json.loads(chat.body)["messages"]
        self.assertTrue(chat.vision)
        self.assertEqual([message["role"] for message in wire], ["system", "user", "assistant", "user"])
        for index, image, text in ((1, "YQ==", "before"), (3, "Yg==", "now")):
            self.assertEqual(wire[index]["content"], [
                {"type": "image_url", "image_url": {"url": "data:image/png;base64," + image}},
                {"type": "text", "text": text},
            ])
        self.assertEqual(wire[2], {"role": "assistant", "content": "<think>literal</think>"})
        self.assertIs(with_images(turns, (next_image,))[1].images[0], first)
        self.assertTrue(prepare_chat(payload(turns), (), 1024, lambda: None).vision)

    def test_storage_counts_shared_png_once_but_wire_counts_occurrences(self):
        image = EncodedImage(b"png", 5)
        self.assertEqual(image_storage((image,) * 16), (5, 3))
        with self.assertRaisesRegex(BasaltError, "16 image"):
            validate_history((Message("user", "", (image,) * 17),))
        old = (Message("user", "", (image,) * 16), Message("assistant", "answer"))
        with self.assertRaisesRegex(BasaltError, "16 image"):
            prepare_chat(payload(compose(old, "", "new", new_user=True)), (image,), 1024, lambda: None)
        with patch("basalt_bridge.integration.images.MAX_TOTAL_PIXELS", 5), self.assertRaisesRegex(BasaltError, "total retained"):
            validate_history((Message("user", "", (image, EncodedImage(b"other", 1))),))

    def test_bounds_and_malformed_history(self):
        with patch("basalt_bridge.messages.MAX_MESSAGES", 2):
            with self.assertRaisesRegex(BasaltError, "turn limit"):
                compose((Message("system", "system"),), "", "user")
        with patch("basalt_bridge.messages.MAX_CHAT_TEXT", 5):
            with self.assertRaisesRegex(BasaltError, "text limit"):
                compose(None, "", "日本")
        for turns in ([], (Message("user", "a"), Message("user", "b")),
                      (Message("user", "a"), Message("system", "late")),
                      (Message("user", "a", ["other"]),)):
            with self.subTest(turns=turns), self.assertRaises(BasaltError):
                validate_history(turns)
