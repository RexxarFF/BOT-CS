"""Print a scoped bot invite. No token required."""
import sys
from pathlib import Path

import discord

from core import load_blueprint
from provision import required_permissions

if __name__ == "__main__":
    if len(sys.argv) != 2 or not sys.argv[1].isdigit():
        raise SystemExit("Использование: python invite.py APPLICATION_ID")
    config = load_blueprint(Path(__file__).with_name("blueprint.json"))
    print(discord.utils.oauth_url(int(sys.argv[1]), permissions=required_permissions(config),
                                  scopes=("bot", "applications.commands")))
