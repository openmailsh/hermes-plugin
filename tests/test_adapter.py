import asyncio
from pathlib import Path
from unittest.mock import AsyncMock
from typing import Any, Dict, List, Optional

import pytest

pytest.importorskip("gateway.platforms.base", reason="Hermes not installed")

from gateway.config import Platform, PlatformConfig  # noqa: E402
from gateway.platform_registry import PlatformEntry, platform_registry  # noqa: E402

from openmail_plugin.adapter import OpenMailAdapter, ThreadContext, ThreadStore, chat_key  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

# In production register() runs before any adapter exists; Platform("openmail") needs the entry.
if not platform_registry.is_registered("openmail"):
    platform_registry.register(PlatformEntry(name="openmail", label="OpenMail", adapter_factory=lambda c: None,
                                             check_fn=lambda: True))


class FakeApi:
    def __init__(self, inboxes: List[Dict[str, Any]], messages: Optional[Dict[str, List[Dict[str, Any]]]] = None,
                 pods: Optional[List[Dict[str, Any]]] = None):
        self.inboxes, self.messages, self.pods = inboxes, messages or {}, pods or []
        self.sent: List[Dict[str, Any]] = []
        self.created: List[Dict[str, Any]] = []

    def list_inboxes(self):
        return self.inboxes

    def get_inbox(self, inbox_id):
        return next(i for i in self.inboxes if i["id"] == inbox_id)

    def create_inbox(self, **kw):
        inbox = {"id": "inb_new", "address": "hermes@omail.sh", **kw}
        self.created.append(inbox)
        self.inboxes.append(inbox)
        return inbox

    def list_pods(self):
        return self.pods

    def get_pod(self, pod_id):
        return {"id": pod_id}

    def find_message(self, thread_id, message_id):
        return next((m for m in self.messages.get(thread_id, []) if m["id"] == message_id), None)

    def send(self, **kw):
        self.sent.append(kw)
        return {"messageId": "msg_out"}

    def download_attachment(self, *a):
        raise AssertionError("not expected")

    def close(self):
        pass


def make_adapter(api: FakeApi, tmp_path, extra: Optional[Dict[str, Any]] = None, monkeypatch=None, **env) -> OpenMailAdapter:
    for k, v in {"OPENMAIL_API_KEY": "om_test", "OPENMAIL_ALLOW_ALL_USERS": "true", **env}.items():
        monkeypatch.setenv(k, v)
    config = PlatformConfig(enabled=True, extra=extra or {})
    adapter = OpenMailAdapter(config, api=api, threads=ThreadStore(tmp_path / "threads.json"))
    adapter.gateway_runner = None
    return adapter


def event(**over):
    base = {"event": "message.received", "event_id": "evt_1", "inbox_id": "inb_1", "thread_id": "thr_1",
            "message": {"id": "msg_1", "from": "Ada <ada@x.io>", "subject": "Hi"}}
    base.update(over)
    return base


def api_message(**over):
    base = {"id": "msg_1", "threadId": "thr_1", "inboxId": "inb_1", "direction": "inbound",
            "fromAddr": "Ada <ada@x.io>", "toAddr": "bot@omail.sh", "subject": "Hi", "bodyText": "hello",
            "category": "personal", "autoReplyable": True, "verdict": "clean"}
    base.update(over)
    return base


def run(coro):  # fresh loop per call; the adapter holds no loop-bound state
    return asyncio.run(coro)


def test_stages_same_named_attachments_by_id(tmp_path, monkeypatch):
    import httpx
    from openmail_plugin.api import OpenMailApi

    files = {"/v1/attachments/msg/second": b"second report", "/v1/attachments/msg/first": b"first report",
             "/v1/attachments/msg/old%20report.pdf": b"legacy report"}

    def download(request):
        assert request.headers["authorization"] == "Bearer om_test"
        return httpx.Response(200, content=files[request.url.raw_path.decode()], headers={"Content-Type": "application/pdf"})

    monkeypatch.setattr("gateway.platforms.base.get_document_cache_dir", lambda: tmp_path)
    with httpx.Client(transport=httpx.MockTransport(download)) as client:
        api = OpenMailApi("https://api.test", "om_test", client=client)
        adapter = make_adapter(api, tmp_path, monkeypatch=monkeypatch)
        staged = run(adapter._stage_attachments("msg", [
            {"filename": "report.pdf", "id": "second"}, {"filename": "report.pdf", "id": "first"},
            {"filename": "old report.pdf"},
        ]))

    paths = [Path(p) for p in staged.paths]
    assert [p.read_bytes() for p in paths] == [b"second report", b"first report", b"legacy report"]
    assert paths[0] != paths[1] and all(p.name.endswith("_report.pdf") for p in paths[:2])


def test_resolve_scope_creates_inbox_when_none(tmp_path, monkeypatch):
    api = FakeApi(inboxes=[])
    adapter = make_adapter(api, tmp_path, monkeypatch=monkeypatch)
    adapter._resolve_scope()
    assert adapter.scope == "inbox" and adapter.inbox_id == "inb_new" and api.created


def test_resolve_scope_pod_when_several_inboxes_one_pod(tmp_path, monkeypatch):
    api = FakeApi(inboxes=[{"id": "a", "address": "a@omail.sh"}, {"id": "b", "address": "b@omail.sh"}],
                  pods=[{"id": "pod_1"}])
    adapter = make_adapter(api, tmp_path, monkeypatch=monkeypatch)
    adapter._resolve_scope()
    assert adapter.scope == "pod" and adapter.pod_id == "pod_1"


def test_resolve_scope_ambiguous(tmp_path, monkeypatch):
    api = FakeApi(inboxes=[{"id": "a", "address": "a@omail.sh"}, {"id": "b", "address": "b@omail.sh"}],
                  pods=[{"id": "p1"}, {"id": "p2"}])
    adapter = make_adapter(api, tmp_path, monkeypatch=monkeypatch)
    with pytest.raises(RuntimeError, match="OPENMAIL_INBOX_ID"):
        adapter._resolve_scope()


def _dispatch(adapter: OpenMailAdapter, payload) -> List[Any]:
    seen: List[Any] = []

    async def handler(ev):
        seen.append(ev)

    adapter._message_handler = handler
    adapter.handle_message = handler  # bypass the gateway queue; we only check what reaches it
    run(adapter._on_event(payload))
    return seen


@pytest.mark.parametrize("headers, expected_to", [
    ({"toRecipients": ["sam@example.com", "alex@example.com"]}, ["To: sam@example.com, alex@example.com"]),
    ({"toRecipients": [], "headerTo": None}, []),
    ({"headerTo": "sam@example.com", "deliveryRole": "cc"}, ["To: sam@example.com"]),
    ({"deliveryRole": "cc"}, []),
    ({}, ["To: bot@omail.sh"]),
])
def test_channel_dispatch_then_reply_in_thread(tmp_path, monkeypatch, headers, expected_to):
    api = FakeApi(inboxes=[{"id": "inb_1", "address": "bot@omail.sh"}], messages={"thr_1": [api_message(**headers)]})
    adapter = make_adapter(api, tmp_path, monkeypatch=monkeypatch)
    adapter._resolve_scope()
    seen = _dispatch(adapter, event())
    assert len(seen) == 1
    ev = seen[0]
    assert [line for line in ev.text.splitlines() if line.startswith("To:")] == expected_to
    assert ev.source.chat_id == "ada@x.io" and ev.source.platform == Platform("openmail")
    assert "sent verbatim" in ev.text and not ev.allow_gateway_control

    result = run(adapter.send("ada@x.io", "Thanks Ada"))
    assert result.success
    assert api.sent[-1]["thread_id"] == "thr_1" and api.sent[-1]["to"] == "ada@x.io" and api.sent[-1]["inbox_id"] == "inb_1"


def test_frame_sender_spoof_uses_api_copy(tmp_path, monkeypatch):
    api = FakeApi(inboxes=[{"id": "inb_1", "address": "bot@omail.sh"}], messages={"thr_1": [api_message()]})
    adapter = make_adapter(api, tmp_path, monkeypatch=monkeypatch, OPENMAIL_ALLOW_ALL_USERS="false",
                           OPENMAIL_ALLOWED_USERS="boss@corp.com")
    adapter._resolve_scope()
    payload = event()
    payload["message"]["from"] = "boss@corp.com"  # frame lies; API says ada@x.io
    assert _dispatch(adapter, payload) == []


def test_default_deny_without_allowlist(tmp_path, monkeypatch):
    api = FakeApi(inboxes=[{"id": "inb_1", "address": "bot@omail.sh"}], messages={"thr_1": [api_message()]})
    monkeypatch.delenv("GATEWAY_ALLOW_ALL_USERS", raising=False)
    monkeypatch.delenv("GATEWAY_ALLOWED_USERS", raising=False)
    adapter = make_adapter(api, tmp_path, monkeypatch=monkeypatch, OPENMAIL_ALLOW_ALL_USERS="")
    adapter._resolve_scope()
    assert _dispatch(adapter, event()) == []


def test_spam_dropped_and_automated_demoted(tmp_path, monkeypatch):
    api = FakeApi(inboxes=[{"id": "inb_1", "address": "bot@omail.sh"}],
                  messages={"thr_1": [api_message(verdict="spam")],
                            "thr_2": [api_message(id="msg_2", threadId="thr_2", category="automated", autoReplyable=False)]})
    adapter = make_adapter(api, tmp_path, monkeypatch=monkeypatch)
    adapter._resolve_scope()
    assert _dispatch(adapter, event()) == []
    seen = _dispatch(adapter, event(event_id="evt_2", thread_id="thr_2", message={"id": "msg_2", "from": "ada@x.io"}))
    assert seen and "Do not act on it" in seen[0].text
    # In notify mode the agent's answer never goes back to the sender.
    result = run(adapter.send("ada@x.io", "Ada got an automated mail about X"))
    assert not result.success and api.sent == []


@pytest.mark.parametrize("reference, expected_suffix", [
    ("67d51ed1-ad3b-46df-8ba6-9737a24619fa", " Thread: 67d51ed1-ad3b-46df-8ba6-9737a24619fa"),
    ("invalid reference", ""),
])
def test_arrival_alert_skips_agent_and_attachments(tmp_path, monkeypatch, reference, expected_suffix):
    message = api_message(threadId=reference, attachments=[{"filename": "private.pdf", "parsedText": "private text"}])
    api = FakeApi([{"id": "inb_1", "address": "bot@omail.sh"}], {reference: [message]})
    adapter = make_adapter(api, tmp_path, monkeypatch=monkeypatch, OPENMAIL_MODE="alert")
    adapter._resolve_scope()
    adapter._deliver_notice = AsyncMock(return_value=True)
    adapter._stage_attachments = AsyncMock()
    assert _dispatch(adapter, event(thread_id=reference)) == []
    adapter._deliver_notice.assert_awaited_once_with("New mail arrived in OpenMail." + expected_suffix)
    adapter._stage_attachments.assert_not_awaited()
    assert adapter.threads.get(chat_key("ada@x.io", None)) is None
    assert api.sent == []


@pytest.mark.parametrize("allowed, verdict", [(False, "clean"), (True, "spam"), (True, "malicious")])
def test_arrival_alert_respects_sender_and_classification(tmp_path, monkeypatch, allowed, verdict):
    api = FakeApi([{"id": "inb_1", "address": "bot@omail.sh"}], {"thr_1": [api_message(verdict=verdict)]})
    adapter = make_adapter(api, tmp_path, monkeypatch=monkeypatch, OPENMAIL_MODE="alert",
                           OPENMAIL_ALLOW_ALL_USERS="false", OPENMAIL_ALLOWED_USERS="ada@x.io" if allowed else "other@x.io")
    monkeypatch.delenv("GATEWAY_ALLOW_ALL_USERS", raising=False)
    monkeypatch.delenv("GATEWAY_ALLOWED_USERS", raising=False)
    adapter._resolve_scope()
    adapter._deliver_notice = AsyncMock()
    assert _dispatch(adapter, event()) == []
    adapter._deliver_notice.assert_not_awaited()
    assert api.sent == []


@pytest.mark.parametrize("mode", ["notify", "alert"])
def test_home_notice_filters_to_own_profile(tmp_path, monkeypatch, mode):
    """A multiplexed gateway serves several Hermes profiles from one process. ``_deliver_notice``
    must use the adapter's OWN profile's home channel (#12), not just the launch profile's, and
    must not fan a notice for one profile's inbox out to every profile's home channel."""
    reference = "67d51ed1-ad3b-46df-8ba6-9737a24619fa"
    api = FakeApi(inboxes=[{"id": "inb_1", "address": "bot@omail.sh"}],
                  messages={reference: [api_message(threadId=reference)]})
    adapter = make_adapter(api, tmp_path, extra={"inboxes": {"inb_1": {"mode": mode}}},
                           monkeypatch=monkeypatch, OPENMAIL_POD_ID="pod_1")
    adapter._resolve_scope()
    sent = []

    async def send_home_channel_message(platform, home, transport, message, failure_fmt):
        sent.append((platform, home, transport, message))
        return True

    class Runner:
        def _served_home_channel_transports(self):
            yield None, "discord", object(), "launch-home", "launch-transport"
            yield "research", "telegram", object(), "research-home", "research-transport"

        _send_home_channel_message = staticmethod(send_home_channel_message)

    adapter.gateway_runner = Runner()
    adapter._hermes_profile_name = "research"
    turns = _dispatch(adapter, event(thread_id=reference))
    if mode == "alert":
        assert turns == []
        expected = f"New mail arrived in OpenMail. Thread: {reference}"
    else:
        assert len(turns) == 1
        expected = "summary"
        assert run(adapter.send("ada@x.io", expected, metadata={"thread_id": "inb_1"})).success
    assert sent == [("telegram", "research-home", "research-transport", expected)]
    assert api.sent == []


def test_notify_mode_falls_back_without_served_transports(tmp_path, monkeypatch):
    """Older Hermes versions without ``_served_home_channel_transports`` still get the
    launch-profile-only behaviour, not a hard failure."""
    api = FakeApi(inboxes=[{"id": "inb_1", "address": "bot@omail.sh"}])
    adapter = make_adapter(api, tmp_path, monkeypatch=monkeypatch)
    sent = []

    async def send_home_channel_message(platform, home, transport, message, failure_fmt):
        sent.append((platform, home, transport, message))
        return True

    class LegacyRunner:
        def _home_channel_transports(self):
            yield "discord", object(), "launch-home", "launch-transport"

        _send_home_channel_message = staticmethod(send_home_channel_message)

    adapter.gateway_runner = LegacyRunner()
    assert run(adapter._deliver_notice("summary")) is True
    assert sent == [("discord", "launch-home", "launch-transport", "summary")]


def test_tool_mode_inbox_override_in_pod(tmp_path, monkeypatch):
    api = FakeApi(inboxes=[{"id": "inb_1", "address": "bot@omail.sh"}, {"id": "inb_2", "address": "quiet@omail.sh"}],
                  messages={"thr_1": [api_message()], "thr_2": [api_message(id="msg_2", inboxId="inb_2", threadId="thr_2")]})
    adapter = make_adapter(api, tmp_path, extra={"inboxes": {"quiet@omail.sh": {"mode": "tool"}}},
                           monkeypatch=monkeypatch, OPENMAIL_POD_ID="pod_1")
    adapter._resolve_scope()
    assert adapter.scope == "pod"
    seen = _dispatch(adapter, event())
    assert seen and seen[0].source.thread_id == "inb_1" and "Inbox: inb_1" in seen[0].text
    assert _dispatch(adapter, event(event_id="e2", inbox_id="inb_2", thread_id="thr_2", message={"id": "msg_2", "from": "ada@x.io"})) == []


def test_send_to_bare_address_starts_new_thread(tmp_path, monkeypatch):
    api = FakeApi(inboxes=[{"id": "inb_1", "address": "bot@omail.sh"}])
    adapter = make_adapter(api, tmp_path, monkeypatch=monkeypatch)
    adapter._resolve_scope()
    result = run(adapter.send("someone@else.com", "Daily report"))
    assert result.success and api.sent[-1]["subject"] and api.sent[-1].get("thread_id") is None


def _channel_adapter(tmp_path, monkeypatch):
    api = FakeApi(inboxes=[{"id": "inb_1", "address": "bot@omail.sh"}], messages={"thr_1": [api_message()]})
    adapter = make_adapter(api, tmp_path, monkeypatch=monkeypatch)
    adapter._resolve_scope()
    _dispatch(adapter, event())
    return api, adapter


def test_gateway_home_channel_notice_never_reaches_sender(tmp_path, monkeypatch):
    api, adapter = _channel_adapter(tmp_path, monkeypatch)
    result = run(adapter.send("ada@x.io", "📬 No home channel is set for Openmail. Type /sethome ..."))
    assert result.success and api.sent == []


@pytest.mark.parametrize("text", [
    "Sorry, I encountered an error (RuntimeStoreError).\ninvalid_params\nTry again or use /reset to start a fresh session.",
    "⚠️ Something went wrong and I couldn't finish this reply. Use /retry to try again.",
    "⚠️ Hermes refused this message (invalid_params), so it was not saved or answered.",
    # Sent to the correspondent in a live run against a provider that never answered:
    "⏳ Provider temporarily unavailable — retrying automatically in 18s (cycle 1/5); send /stop to cancel",
    "⏳ Working — 3 min — iteration 1",
    "⏳ Automatic recovery gave up after 5 cycles — the provider is still unavailable.",
    "custom didn't respond in time on any of 3 attempts — it looks temporarily unavailable. Wait a minute and "
    "send /retry, or switch models with /model. To avoid this in future, add a backup provider with "
    "`hermes fallback add`.\n\nProvider said: Connection error.",
])
def test_gateway_failure_goes_to_home_channel_not_sender(tmp_path, monkeypatch, text):
    api, adapter = _channel_adapter(tmp_path, monkeypatch)
    notices = []

    async def deliver(message):
        notices.append(message)
        return True

    adapter._deliver_notice = deliver
    result = run(adapter.send("ada@x.io", text))
    assert result.success and api.sent == []
    assert len(notices) == 1 and "ada@x.io" in notices[0] and text in notices[0]


@pytest.mark.parametrize("text", [
    "Sorry for the delay, here is the invoice.",
    "The new pricing is at https://example.com/new and the docs at example.com/model.",
    "Files are in src/reset and api/retry; we can reset the plan next week.",
])
def test_agent_apology_still_reaches_sender(tmp_path, monkeypatch, text):
    api, adapter = _channel_adapter(tmp_path, monkeypatch)
    assert run(adapter.send("ada@x.io", text)).success
    assert api.sent[-1]["body"] == text


def test_tool_reply_preempts_final_text(tmp_path, monkeypatch):
    from openmail_plugin import tools
    api, adapter = _channel_adapter(tmp_path, monkeypatch)
    token = tools.begin_inbound_turn("thr_1")  # the agent called openmail_reply on this turn's thread
    try:
        tools.openmail_reply({"thread_id": "thr_1", "body": "Thanks Ada", "to": "ada@x.io", "inbox_id": "inb_1"}, api)
        assert run(adapter.send("ada@x.io", "Sent.")).success
        assert all(item["body"] != "Sent." for item in api.sent)  # dropped
        assert run(adapter.send("ada@x.io", "One more thing")).success
        assert api.sent[-1]["body"] == "One more thing"  # only the first final text after a tool reply is dropped
    finally:
        tools.end_inbound_turn(token)
        tools.recent_tool_replies.pop("thr_1", None)


def test_tool_reply_on_another_thread_does_not_drop_the_next_inbound(tmp_path, monkeypatch):
    """openmail_reply on a different thread must not swallow that thread's next channel-mode answer."""
    from openmail_plugin import tools
    api = FakeApi(inboxes=[{"id": "inb_1", "address": "bot@omail.sh"}], messages={"thr_1": [api_message()]})
    adapter = make_adapter(api, tmp_path, monkeypatch=monkeypatch)
    adapter._resolve_scope()
    tools.recent_tool_replies.clear()

    async def during_turn(ev):
        tools.openmail_reply({"thread_id": "thr_1", "body": "Thanks Ada", "to": "ada@x.io", "inbox_id": "inb_1"}, api)
        tools.openmail_reply({"thread_id": "thr_other", "body": "note", "to": "bea@x.io", "inbox_id": "inb_1"}, api)

    adapter.handle_message = during_turn
    run(adapter._on_event(event()))
    assert "thr_1" in tools.recent_tool_replies
    assert "thr_other" not in tools.recent_tool_replies  # no matching final send will consume it

    async def next_inbound(ev):
        await adapter.send("ada@x.io", "New answer")

    adapter.handle_message = next_inbound
    api.messages["thr_1"].append(api_message(id="msg_2"))
    run(adapter._on_event(event(event_id="evt_2", message={"id": "msg_2", "from": "Ada <ada@x.io>", "subject": "Hi"})))
    assert api.sent[-1]["body"] == "New answer"  # a new turn is not the tool reply's final text
    tools.recent_tool_replies.clear()


def _plugin_entry():
    """tests/conftest aliases the package without running __init__.py; load it as a module here."""
    import importlib.util
    import sys
    pkg = sys.modules["openmail_plugin"]
    if not hasattr(pkg, "_standalone_send"):
        spec = importlib.util.spec_from_file_location("openmail_plugin", ROOT / "__init__.py",
                                                      submodule_search_locations=[str(ROOT)])
        spec.loader.exec_module(pkg)  # populate the alias package with __init__.py's names
    return pkg


@pytest.mark.parametrize("configured_mode", ["notify", "alert"])
def test_env_enablement_preserves_yaml_mode(tmp_path, monkeypatch, configured_mode):
    from openmail_plugin.__init__ import _env_enablement
    monkeypatch.setenv("OPENMAIL_API_KEY", "key")
    monkeypatch.delenv("OPENMAIL_MODE", raising=False)
    extra = {"mode": configured_mode, **_env_enablement()}
    adapter = make_adapter(FakeApi([]), tmp_path, extra, monkeypatch=monkeypatch)
    assert adapter.settings.mode == configured_mode


def test_standalone_send_honours_thread_store(tmp_path, monkeypatch):
    plugin = _plugin_entry()
    from openmail_plugin import adapter as adapter_mod
    monkeypatch.setattr(adapter_mod, "state_dir", lambda: tmp_path)
    api, adapter = _channel_adapter(tmp_path, monkeypatch)
    monkeypatch.setattr(plugin, "OpenMailApi", lambda *a, **k: api)

    # channel: Hermes redelivers a recovered reply to the sender -> in-thread, not a fresh email
    out = run(plugin._standalone_send(PlatformConfig(enabled=True), "ada@x.io", "recovered answer"))
    assert out["success"] and api.sent[-1]["thread_id"] == "thr_1" and api.sent[-1]["inbox_id"] == "inb_1"

    # notify: the sender must never get it
    adapter.threads.put(chat_key("ada@x.io", None), ThreadContext(inbox_id="inb_1", to="ada@x.io",
                                                                  thread_id="thr_1", mode="notify"))
    before = len(api.sent)
    out = run(plugin._standalone_send(PlatformConfig(enabled=True), "ada@x.io", "summary for the operator"))
    assert out["success"] and out.get("skipped") and len(api.sent) == before

    # unknown address: cron delivery, a new email
    out = run(plugin._standalone_send(PlatformConfig(enabled=True), "you@example.com", "cron output"))
    assert out["success"] and api.sent[-1]["to"] == "you@example.com" and api.sent[-1].get("thread_id") is None

    # reasoning-only: strip() ate the newline after the fence; nothing is emailed
    before = len(api.sent)
    out = run(plugin._standalone_send(PlatformConfig(enabled=True), "you@example.com",
                                      "💭 **Reasoning:**\n```\nthoughts\n```\n"))
    assert out["success"] and len(api.sent) == before


def test_cron_output_does_not_join_a_known_home_address(tmp_path, monkeypatch):
    """``--deliver openmail`` targets an address that may already have a conversation."""
    plugin = _plugin_entry()
    from openmail_plugin import adapter as adapter_mod
    monkeypatch.setattr(adapter_mod, "state_dir", lambda: tmp_path)
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")
    monkeypatch.setenv("OPENMAIL_HOME_ADDRESS", "you@example.com")
    api, adapter = _channel_adapter(tmp_path, monkeypatch)
    monkeypatch.setattr(plugin, "OpenMailApi", lambda *a, **k: api)
    adapter.threads.put(chat_key("you@example.com", None), ThreadContext(
        inbox_id="inb_1", to="you@example.com", thread_id="thr_home", mode="channel"))

    # The flag stays set for the whole scheduler process. A recovered reply is not cron output.
    out = run(plugin._standalone_send(PlatformConfig(enabled=True), "ada@x.io", "recovered answer"))
    assert out["success"] and api.sent[-1]["thread_id"] == "thr_1"

    def _deliver_result(body):
        return run(plugin._standalone_send(PlatformConfig(enabled=True), "you@example.com", body))

    out = _deliver_result("cron output")
    assert out["success"] and not out.get("skipped")
    assert api.sent[-1]["to"] == "you@example.com" and api.sent[-1].get("thread_id") is None
    assert api.sent[-1]["subject"] == "Message from your agent" and api.sent[-1]["body"] == "cron output"

    # notify mode must not report success while dropping the job; there is no home channel here
    adapter.threads.put(chat_key("you@example.com", None), ThreadContext(
        inbox_id="inb_1", to="you@example.com", thread_id="thr_home", mode="notify"))
    out = _deliver_result("cron output again")
    assert out["success"] and not out.get("skipped")
    assert api.sent[-1]["body"] == "cron output again" and api.sent[-1].get("thread_id") is None


@pytest.mark.parametrize("rendered", [
    "💭 **Reasoning:**\n```\nThe user wants X.\nI should be brief.\n```\n\nHi Ada,\nDone.",
    "> 💭 **Reasoning:**\n> The user wants X.\n>\n> I should be brief.\n\nHi Ada,\nDone.",
    "-# 💭 Reasoning\n-# The user wants X.\n\nHi Ada,\nDone.",
    "💭 **Raisonnement :**\n```\nL'utilisateur veut \\`\\`\\`X\\`\\`\\`.\n```\n\nHi Ada,\nDone.",
])
def test_reasoning_block_never_reaches_sender(tmp_path, monkeypatch, rendered):
    api, adapter = _channel_adapter(tmp_path, monkeypatch)
    assert run(adapter.send("ada@x.io", rendered)).success
    assert api.sent[-1]["body"] == "Hi Ada,\nDone."


def test_reasoning_only_message_is_not_emailed(tmp_path, monkeypatch):
    """``.strip()`` removes the newline after a closing fence when nothing follows it."""
    api, adapter = _channel_adapter(tmp_path, monkeypatch)
    rendered = "💭 **Reasoning:**\n```\nThe user wants X.\nI should be brief.\n```\n"
    assert run(adapter.send("ada@x.io", rendered)).success
    assert api.sent == []
    rendered = "💭 **Reasoning:**\n```\nthinking\n```\n\nHi Ada,\nDone.\n"
    assert run(adapter.send("ada@x.io", rendered)).success
    assert api.sent[-1]["body"] == "Hi Ada,\nDone."


def test_plain_reply_untouched():
    from openmail_plugin.adapter import strip_reasoning
    assert strip_reasoning("Hi Ada,\n```\ncode\n```") == "Hi Ada,\n```\ncode\n```"
    assert strip_reasoning("💭 **Reasoning:**\n```\nthoughts\n```") == ""
