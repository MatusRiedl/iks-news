"""Repository helper bot (`BOT_PROFILE=helper`): answers questions about your
projects from their GitHub repos, as the owner's assistant, in English.

It runs as a second container from the same image with its own token, env file
(`.env.helper`) and data directory, so it shares no state with the news bot.
"""
