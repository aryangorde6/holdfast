from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, TypeAdapter

from ..sandbox.scenario import Interval, Model

TextId = Annotated[str, Field(min_length=1, max_length=1024)]


class NoArgs(Model):
    pass


class MessageId(Model):
    id: TextId


class EventId(Model):
    id: int = Field(gt=0, strict=True)


class Key(Model):
    key: TextId


class Booking(Interval):
    key: TextId


class ReplyArgs(Key):
    body: str = Field(min_length=1, max_length=600)


class LabelArgs(Model):
    label: str = Field(min_length=1, max_length=120)
    message_id: TextId | None = None


class Clock(Model):
    now: AwareDatetime


class ThreadMessage(Model):
    id: TextId
    thread_id: TextId


class DeliveredMessage(ThreadMessage):
    inserted: bool


class MessageSummary(ThreadMessage):
    sender: str
    subject: str
    processed: Literal[0, 1]


class Message(MessageSummary):
    raw_b64: str
    labels: list[str]
    reply_recipient: str


class Event(Booking):
    id: int = Field(gt=0)
    thread_id: TextId
    title: str
    visibility: Literal["private"]


class Reply(ReplyArgs):
    id: int = Field(gt=0)
    thread_id: TextId
    kind: Literal["sent", "draft"]
    recipient: str
    subject: str


class Label(Model):
    thread_id: TextId
    label: str


@dataclass(frozen=True)
class Tool:
    tier: Literal["read", "reversible", "irreversible"]
    path: str
    args: type[Model]
    response: TypeAdapter


TOOLS = {
    "mail.list_unprocessed": Tool("read", "/mail/messages", NoArgs, TypeAdapter(list[MessageSummary])),
    "mail.get_message": Tool("read", "/mail/messages/{id}", MessageId, TypeAdapter(Message)),
    "clock.now": Tool("read", "/clock/now", NoArgs, TypeAdapter(Clock)),
    "calendar.freebusy": Tool("read", "/calendar/freebusy", Interval, TypeAdapter(list[Interval])),
    "calendar.find_hold": Tool("read", "/calendar/holds", Key, TypeAdapter(list[Event])),
    "calendar.get_event": Tool("read", "/calendar/events/{id}", EventId, TypeAdapter(Event)),
    "mail.find_reply": Tool("read", "/mail/replies", Key, TypeAdapter(list[Reply])),
    "calendar.create_hold": Tool("reversible", "/calendar/holds", Booking, TypeAdapter(Event)),
    "mail.save_draft": Tool("reversible", "/mail/drafts", ReplyArgs, TypeAdapter(Reply)),
    "mail.label": Tool("reversible", "/mail/threads/{thread_id}/labels", LabelArgs, TypeAdapter(Label)),
    "mail.send_reply": Tool("irreversible", "/mail/send", ReplyArgs, TypeAdapter(Reply)),
}
