"""Immutable conversation turns carried by the BASALT_MESSAGES output."""

from dataclasses import dataclass, field, replace

from .integration.images import EncodedImage, MAX_IMAGES, image_storage
from .types import BasaltError, ErrorCode

# B-2 allowed up to 2 Mi characters (up to 8 MiB UTF-8) in the prompts.
# Reserve room for the existing 2 MiB response before sending a Chat.
MAX_CHAT_TEXT = 8 * 1024 * 1024
MAX_HISTORY_TEXT = MAX_CHAT_TEXT + 2 * 1024 * 1024
MAX_MESSAGES = 2 * MAX_IMAGES + 2


@dataclass(frozen=True)
class Message:
    role: str
    text: str = field(repr=False)
    images: tuple[EncodedImage, ...] = field(default=(), repr=False)


def history_images(messages):
    return tuple(image for turn in messages for image in turn.images)


def validate_history(messages, *, for_chat=False):
    if messages is None and not for_chat:
        return ()
    if type(messages) is not tuple:
        raise BasaltError(ErrorCode.CONFIG, "Connect a Basalt messages output.")
    if len(messages) > MAX_MESSAGES - int(for_chat):
        raise BasaltError(ErrorCode.CONFIG, "Basalt conversation exceeds the turn limit.")
    expected = "user"
    total = 0
    for index, turn in enumerate(messages):
        if (type(turn) is not Message or type(turn.text) is not str or type(turn.images) is not tuple
                or (turn.role != "user" and turn.images)):
            raise BasaltError(ErrorCode.CONFIG, "Invalid Basalt message. Only user messages may contain images.")
        if turn.role == "system" and index == 0:
            if not turn.text.strip():
                raise BasaltError(ErrorCode.CONFIG, "Basalt requires a nonblank system message.")
        elif turn.role == expected:
            if turn.role == "assistant" and not turn.text.strip():
                raise BasaltError(ErrorCode.CONFIG, "Basalt requires a nonblank assistant message.")
            expected = "assistant" if expected == "user" else "user"
        else:
            raise BasaltError(ErrorCode.CONFIG, "Basalt messages must alternate user and assistant after an optional system message.")
        try:
            total += len(turn.text.encode("utf-8"))
        except UnicodeError:
            raise BasaltError(ErrorCode.CONFIG, "Basalt message text must be valid UTF-8.") from None
        if total > (MAX_CHAT_TEXT if for_chat else MAX_HISTORY_TEXT):
            raise BasaltError(ErrorCode.CONFIG, "Basalt conversation exceeds the retained text limit.")
    images = history_images(messages)
    if len(images) > MAX_IMAGES:
        raise BasaltError(ErrorCode.CONFIG, "A Basalt conversation accepts at most 16 image occurrences.")
    image_storage(images)
    return messages


def _set_system(history, text):
    start = 1 if history and history[0].role == "system" else 0
    return (Message("system", text), *history[start:])


def append_message(history, role, text, images):
    history = validate_history(history)
    if role not in ("system", "user", "assistant") or type(text) is not str:
        raise BasaltError(ErrorCode.CONFIG, "Select a valid message role and text.")
    if images and role != "user":
        raise BasaltError(ErrorCode.CONFIG, "Only user messages may contain images.")
    if not text.strip() and not images:
        raise BasaltError(ErrorCode.CONFIG, "Enter message text or connect a user image.")
    history = _set_system(history, text) if role == "system" else (*history, Message(role, text, images))
    return validate_history(history)


def compose(history, system, prompt, images=(), *, new_user=False):
    history = validate_history(history)
    if system.strip():
        history = _set_system(history, system)
    last = history[-1].role if history else None
    if prompt or images or new_user or last in (None, "system"):
        if last == "user":
            raise BasaltError(ErrorCode.CONFIG, "The history already ends in a user message. Leave the new prompt and images empty to answer it.")
        history = (*history, Message("user", prompt, images))
    elif last != "user":
        raise BasaltError(ErrorCode.CONFIG, "Add a user prompt or image after the assistant message.")
    return validate_history(history, for_chat=True)


def with_images(history, images):
    if not images:
        return history
    if not history or history[-1].role != "user":
        raise BasaltError(ErrorCode.CONFIG, "Basalt Chat images require a user message.")
    return (*history[:-1], replace(history[-1], images=(*history[-1].images, *images)))
