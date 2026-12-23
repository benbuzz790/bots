"""Issue #244: a new CLI bot's system prompt records the date it was created.

The line goes in the system prompt once, when the CLI creates the bot, and is not
updated afterwards; user messages are left alone.
"""

import datetime

from bots.dev import bot_session
from bots.dev.bot_session import add_instantiation_date
from bots.foundation.anthropic_bots import AnthropicBot

DAY = datetime.date(2026, 12, 19)


def _bot():
    return AnthropicBot(api_key="dummy-key", autosave=False)


def test_line_is_added_to_an_empty_system_prompt():
    bot = _bot()
    add_instantiation_date(bot, DAY)
    assert bot.system_message == "Instantiation date: 2026-12-19"


def test_existing_system_prompt_is_kept():
    bot = _bot()
    bot.set_system_message("You review code.")
    add_instantiation_date(bot, DAY)
    assert bot.system_message == "You review code.\nInstantiation date: 2026-12-19"


def test_line_is_not_added_twice_or_updated():
    bot = _bot()
    add_instantiation_date(bot, DAY)
    add_instantiation_date(bot, DAY + datetime.timedelta(days=3))
    assert bot.system_message == "Instantiation date: 2026-12-19"


def test_default_date_is_today():
    bot = _bot()
    add_instantiation_date(bot)
    assert bot.system_message == f"Instantiation date: {datetime.date.today().isoformat()}"


def test_new_cli_bot_gets_the_line(monkeypatch):
    def make_bot(**kwargs):
        return AnthropicBot(api_key="dummy-key", autosave=False, **kwargs)

    monkeypatch.setattr(bot_session, "AnthropicBot", make_bot)
    session = bot_session.BotSession(auto_initialize=False)
    session._initialize_new_bot()
    line = f"Instantiation date: {datetime.date.today().isoformat()}"
    assert session.bot.system_message == line
    # Send a prompt with only the API call stubbed, so the check covers what respond stores
    monkeypatch.setattr(AnthropicBot, "_cvsn_respond", lambda self: ("ok", self.conversation))
    session.bot.respond("hello")
    assert session.bot.conversation.role == "user"
    assert session.bot.conversation.content == "hello"
    assert line not in str(session.bot.conversation._root_dict())
