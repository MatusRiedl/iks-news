import os

# One image, two bots: BOT_PROFILE=helper starts the repository helper instead of the news bot.
if os.getenv("BOT_PROFILE", "").strip().lower() == "helper":
    from .helper.bot import run
else:
    from .bot import run


run()
